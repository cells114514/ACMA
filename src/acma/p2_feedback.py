"""Independent, action-specific postconditions for primitive desktop tools."""
class ActionResultError(RuntimeError):
    """A completed queue result that must not be flattened into an unknown error."""
    def __init__(self,action_id,state,result,tool,args):
        import copy
        refused=state=='refused'
        pointer=result.get('pointer_verification') or {}
        checks=pointer.get('checks') or []
        identity_confirmed=bool(checks) and all(c.get('hit_root')==args.get('window_id') and c.get('hit_pid')==args.get('pid') for c in checks)
        other_roots={c.get('hit_root') for c in checks if c.get('hit_pid')==args.get('pid') and c.get('hit_root') and c.get('hit_root')!=args.get('window_id')}
        different_root=bool(other_roots)
        element_unconfirmed=identity_confirmed and pointer.get('reason')=='element_identity_evidence_unconfirmed'
        label_unconfirmed=not element_unconfirmed and identity_confirmed and any(c.get('label_matched') is False for c in checks)
        outside=pointer.get('reason')=='target_outside_observed_window_bounds'
        code='target_outside_viewport' if outside else 'target_window_mismatch' if different_root else 'target_element_unconfirmed' if element_unconfirmed else 'target_label_unconfirmed' if label_unconfirmed else 'pointer_precheck_failed' if pointer else 'action_refused' if refused else 'action_result_not_confirmed'
        supplied=result.get('refusal') if isinstance(result.get('refusal'),dict) else {}
        code=supplied.get('code') or code
        message=('目标点击点在窗口可视范围之外；先滚入可视区，刷新引用后再点击' if outside else '命中同进程的另一个窗口；当前请求仍指向旧窗口，不能操作该控件' if different_root else '目标窗口匹配，但控件类型、位置或名称证据不足以确认同一目标' if element_unconfirmed else '目标窗口身份匹配，但坐标命中未能确认目标元素名称' if label_unconfirmed else str(result.get('error') or '操作结果未确认'))
        detail={'code':code,'tool':tool,'stage':supplied.get('stage') or ('pointer_precheck' if pointer else 'executor'),
                'reason':pointer.get('reason') or result.get('error') or state,
                'requested_target':{k:args[k] for k in ('pid','window_id') if k in args},
                'automatic_action_retry':False}
        self.feedback={'action_id':action_id,'state':state,'effect':'refused' if refused else 'unknown',
                       'dispatched':False if refused else None,'error':message,
                       'refusal' if refused else 'failure':detail,
                       'verification':{'status':'refused' if refused else 'unknown','reason':message},
                       'hint':'本次目标动作未执行。查看具体检查结果并重新定位或换策略；仅刷新引用再重复同一点击不能解决命中校验问题。' if refused else '是否执行仍未知；先核对证据，禁止重发。'}
        if outside:self.feedback['hint']='此次点击未派发。目标元素虽然存在于UIA树，但点击点在窗口之外；先使用scroll_to_element或在已观察的滚动容器内滚动，独立回读后再点击新引用。重新激活或重复读取不会让屏幕外元素变得可见。'
        if different_root:
            self.feedback['refusal' if refused else 'failure']['observed_other_windows']=[{'pid':args.get('pid'),'window_id':h} for h in sorted(other_roots)]
            self.feedback['hint']='此次点击和后续输入均未派发。元素树可能包含同进程的另存为等独立对话框。先list_windows重新核对窗口标题与身份，再bring_to_front激活正确对话框，并在该窗口get_window_state获取新引用；不要继续用主窗口编号操作对话框，不要仅刷新旧窗口后重试。观测到的另一个窗口编号只是线索，不自动授权。'
        if element_unconfirmed and pointer.get('provider_confirmation',{}).get('attempted'):
            detail['code']='target_provider_inconsistent'
            detail['provider_confirmation_reason']=pointer['provider_confirmation'].get('reason')
            self.feedback['error']='元素读取路径不一致，补充读取仍未确认唯一且位置稳定的目标；未派发点击'
            self.feedback['verification']['reason']=self.feedback['error']
            self.feedback['hint']='已补做一次只读控件确认，旧元素引用可能失效。检查provider_confirmation的具体原因；必要时读取截图定位，不要仅刷新后反复使用同一元素点击。'
        if code=='launch_preflight_failed':self.feedback['hint']='确定在启动前失败，目标程序未被启动。先用list_apps读取真实EXE类型bundle_id，改用已观察的客户机完整路径；不要重复同一个无法解析的短名。不得修改黑名单或扩大任务范围。'
        # Preserve complete executor evidence in feedback; context applies bounded summaries.
        for key in ('pointer_verification','focus','focus_verification','dispatch','input','response_file','diagnostic_snapshot','window_transition'):
            if key in result:self.feedback[key]=copy.deepcopy(result[key])
        super().__init__('P1 action '+action_id+' ended '+state+': '+message+'; no automatic action repeat')


def field_value(policy, state):
    if hasattr(policy,'read_field'):return policy.read_field(state)
    edits=[e for e in state.get('elements',[]) if e.get('role')=='Edit' and e.get('enabled')]
    if getattr(policy,'capabilities',False):
        edits=[e for e in edits if e.get('label')=='测试文本']
    elif not hasattr(policy,'text'):
        edits=[e for e in edits if e.get('label')=='地址和搜索栏']
    return edits[0].get('value') if len(edits)==1 else None


def verify_action(tool, args, policy, state=None, focus=None, clicked=None):
    state=state or {}; focus=focus or {}
    value=field_value(policy,state)
    result={'status':'unknown','reason':'postcondition not observable for this action'}
    if tool=='type_text':
        expected=args['text'] if getattr(policy,'model_managed',False) else policy.text if hasattr(policy,'text') else policy.query
        result.update(expected=expected,actual=value)
        if value is not None:
            result.update(status='confirmed' if value==expected else 'mismatch',
                          reason='independent target field readback')
    elif tool=='bring_to_front':
        fg=focus.get('window_foreground',{})
        if fg.get('status')=='known':
            result.update(status='confirmed' if fg.get('is_target') else 'mismatch',
                          reason='independent foreground window observation')
    elif tool=='click':
        control=focus.get('control_focus',{})
        if clicked and clicked.get('role')=='Edit':
            result['expected_focus_label']=clicked.get('label')
            if control.get('status')=='known' and control.get('label_status')=='known':
                result.update(status='confirmed' if control.get('label')==clicked.get('label') else 'mismatch',
                              reason='independent keyboard focus observation',actual_focus_label=control.get('label'))
    elif tool=='press_key':
        key=args['key'].lower()
        if key=='a' and args.get('modifiers')==['ctrl']:
            selection=focus.get('selection',{})
            control=focus.get('control_focus',{})
            edits=[e for e in state.get('elements',[]) if e.get('role')=='Edit' and e.get('enabled')
                   and (hasattr(policy,'text') or e.get('label')=='地址和搜索栏')]
            matching=(len(edits)==1 and control.get('label_status')=='known' and control.get('label')==edits[0].get('label'))
            if (matching and value is not None and selection.get('status')=='known'
                    and not selection.get('length_truncated')):
                length=len(value.encode('utf-16-le'))//2
                full=(selection.get('length')==length and selection.get('start',0)==0)
                result.update(status='confirmed' if full else 'mismatch',reason='selected length compared with target field',
                              selected_length=selection.get('length'),field_length=length)
        elif key=='enter' and hasattr(policy,'matches_url') and not hasattr(policy,'text'):
            urls=[e.get('value') for e in state.get('elements',[]) if e.get('role')=='Document']
            result.update(reason='navigation may still be loading; do not resubmit',
                          results_ready=policy.verified(state))
            if any(policy.matches_url(u) for u in urls):
                result.update(status='confirmed',reason='document URL confirms navigation; results may still load')
    return result
