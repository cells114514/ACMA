"""SAMG-4d：低强度增量排序的 advisory 策略（隔离、默认关闭、绝不执行）。

输入（全部只读、已验证）：
- 最近一次**已验证**的全局排序（`controlled_rank` 的审计：`input_digest`/`generation`/`order`/`partial`）；
- 当前目标与刚完成的步骤；
- 最新**同代** ready 快照（`ready_snapshot.snapshot` 的结果，自带 `digest`/`stale_generation`/截断标记）；
- dirty 路由变化与紧急信号（用户显式高优先级）。

输出：`{'action': 'continue|select|replan|wait', 'goal_id', 'step_id', 'reason', 'evidence'}`。
**只给建议**：不写库、不派发、不切换、不抢租约。持久化与 CAS 留给 4e。

策略（确定性优先；不满足安全边界时一律 wait/replan，绝不用旧排序推进）：
1. 快照 `stale_generation`、`partial`、`stale_ranking`（排序 digest ≠ 快照 digest）⇒ 不推进；
2. 目标取消/丢失、依赖失效 ⇒ `replan`（若排序仍匹配）或 `wait`；
3. 恢复点不 `proven`/`not_applicable` 的候选不选；
4. 默认**延续**当前目标：同一目标仍有 ready 步骤且排序未变 ⇒ `continue`；
5. **最小稳定区间**：新选择在 `min_stable` 个观测内不切换，除非收益差超过 `switch_cost`
   （A→B→A 回到原选择时不反复）；
6. 紧急信号可跳过稳定区间，但仍须满足 1–3 的安全边界。
"""
from __future__ import annotations

DEFAULT_MIN_STABLE = 2
DEFAULT_SWITCH_COST = 3.0


class AdvisoryPolicy:
    def __init__(self, min_stable=DEFAULT_MIN_STABLE, switch_cost=DEFAULT_SWITCH_COST):
        self.min_stable = int(min_stable)
        self.switch_cost = float(switch_cost)
        self.selected = None            # {'goal_id','step_id','digest'}
        self.observations = 0
        self.blocked = 0
        self.waiting = 0
        self.decisions = 0          # 仅在内存，不持久化（4e 负责）

    # ---- 安全边界 ----
    @staticmethod
    def _unsafe(snapshot, ranking, ranking_generation=None, versions=None):
        """安全边界：必须把**传入的当前快照**与排序真正绑定起来。"""
        if snapshot.get('stale_generation'):
            return 'stale_generation'
        if (snapshot.get('partial') or snapshot.get('truncated')
                or snapshot.get('scan_truncated') or snapshot.get('steps_truncated')):
            return 'snapshot_incomplete'
        if not snapshot.get('candidates'):
            return 'no_ready_candidate'
        if ranking is None:
            return 'ranking_missing'
        if ranking.get('partial'):
            return 'ranking_partial'
        source = ranking.get('source_snapshot_digest')
        if not source:
            return 'ranking_unbound'          # 没有程序生成的来源摘要 ⇒ 不可自证
        if source != snapshot.get('digest'):
            return 'ranking_stale_digest'     # 旧摘要，不能推进
        if ranking.get('generation') and snapshot.get('generation') \
                and ranking['generation'] != snapshot['generation']:
            return 'ranking_other_generation'
        if ranking_generation and snapshot.get('generation') \
                and ranking_generation != snapshot['generation']:
            return 'other_generation'
        if versions:
            # 同 ID 但版本/dirty 变化 ⇒ 旧排序失效
            for goal_id, expected in versions.items():
                for candidate in snapshot.get('candidates') or []:
                    if candidate.get('goal_id') != goal_id:
                        continue
                    actual = (candidate.get('plan_revision'), candidate.get('dirty_seq'),
                              candidate.get('route_version'))
                    if tuple(expected) != actual:
                        return 'ranking_versions_stale'
        return None

    def _eligible(self, snapshot, ranking):
        """可按排序选择的目标：恢复点可信 + 在排序出现（若排序给出顺序）。"""
        order = [(o['goal_id'], o['step_id']) for o in (ranking or {}).get('order') or []]
        allowed = set(order) or None
        result = []
        for candidate in snapshot.get('candidates') or []:
            if candidate.get('restore_point') not in ('proven', 'not_applicable'):
                continue
            for step in candidate.get('ready_steps') or []:
                if allowed is not None and (candidate['goal_id'], step['step_id']) not in allowed:
                    continue
                result.append({'goal_id': candidate['goal_id'], 'step_id': step['step_id'],
                               'restore_point': candidate['restore_point'],
                               'priority': candidate.get('declared_priority') or '',
                               'deadline': candidate.get('deadline') or ''})
        return result

    def decide(self, snapshot, ranking, current=None, just_completed=None,
               dirty=False, urgent=False, enabled=False, ranking_generation=None,
               versions=None):
        """返回建议动作；不改变任何账本状态。"""
        self.decisions += 1
        self.observations += 1
        if not enabled:
            return {'action': 'off', 'reason': 'advisory_disabled', 'evidence': {}}
        problem = self._unsafe(snapshot, ranking, ranking_generation=ranking_generation,
                               versions=versions)
        if problem is not None:
            self.waiting += 1
            return {'action': 'wait', 'reason': problem,
                    'evidence': {'snapshot_digest': snapshot.get('digest'),
                                 'ranking_digest': (ranking or {}).get('input_digest')}}
        eligible = self._eligible(snapshot, ranking)
        if not eligible:
            self.waiting += 1
            return {'action': 'wait', 'reason': 'no_trusted_candidate',
                    'evidence': {'snapshot_digest': snapshot.get('digest')}}
        current_goal = (current or {}).get('goal_id')
        current_steps = {s['goal_id'] for s in eligible}
        if dirty and current_goal not in current_steps:
            return {'action': 'replan', 'reason': 'route_changed_without_ready_step',
                    'evidence': {'snapshot_digest': snapshot.get('digest'),
                                 'current_goal': current_goal}}
        # 延续当前目标
        if (not urgent and current_goal and current_goal in current_steps and self.selected
                and self.selected['goal_id'] == current_goal):
            return self._keep(eligible, snapshot, 'continue',
                              'continue_current_goal', current_goal)
        if current_goal and current_goal in current_steps and self.selected is None:
            return self._keep(eligible, snapshot, 'continue', 'adopt_current_goal', current_goal)
        best = eligible[0]
        # 稳定区间：未满 min_stable 且收益差未超阈值 ⇒ 保持原选择
        if (self.selected and not urgent
                and self.observations <= self.min_stable
                and self.selected['goal_id'] in current_steps):
            return self._keep(eligible, snapshot, 'continue',
                              'stability_window', self.selected['goal_id'])
        if self.selected and not urgent and self.selected['goal_id'] != best['goal_id']:
            gain = self._gain(eligible, self.selected['goal_id'], best['goal_id'])
            if gain < self.switch_cost:
                return self._keep(eligible, snapshot, 'continue', 'switch_cost_not_met',
                                  self.selected['goal_id'])
        self.selected = {'goal_id': best['goal_id'], 'step_id': best['step_id'],
                         'snapshot_digest': snapshot.get('digest')}
        return {'action': 'select', 'goal_id': best['goal_id'], 'step_id': best['step_id'],
                'reason': 'urgent_override' if urgent else 'ranked_order',
                'evidence': {'snapshot_digest': snapshot.get('digest'),
                             'ranking_digest': (ranking or {}).get('input_digest'),
                             'restore_point': best['restore_point']}}

    def _keep(self, eligible, snapshot, action, reason, goal_id):
        step = next((s for s in eligible if s['goal_id'] == goal_id), eligible[0])
        self.selected = {'goal_id': step['goal_id'], 'step_id': step['step_id'],
                         'snapshot_digest': snapshot.get('digest')}
        return {'action': action, 'goal_id': step['goal_id'], 'step_id': step['step_id'],
                'reason': reason,
                'evidence': {'snapshot_digest': snapshot.get('digest'),
                             'restore_point': step['restore_point']}}

    @staticmethod
    def _gain(eligible, old_goal, new_goal):
        """收益差：用作切换成本比较（优先级/截止仅在快照里，此处保守取 1.0 单位）。"""
        old = next((s for s in eligible if s['goal_id'] == old_goal), None)
        new = next((s for s in eligible if s['goal_id'] == new_goal), None)
        if old is None or new is None:
            return 0.0
        old_rank = 0 if old['priority'] else 1
        new_rank = 0 if new['priority'] else 1
        return float(old_rank - new_rank) + 0.5

    def state(self):
        return {'selected': self.selected, 'observations': self.observations,
                'decisions': self.decisions, 'waiting': self.waiting,
                'blocked': self.blocked, 'min_stable': self.min_stable,
                'switch_cost': self.switch_cost, 'advisory_only': True, 'wrote': False}
