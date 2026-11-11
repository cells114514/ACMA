"""Order by expected lifetime: shared rules, task, loaded docs, then live state."""
STABLE_KEYS=(
    'response_protocol','task_contract_conventions','working_context_schema',
    'task_contract_schema','observation_channels','observation_guidance',
    'evidence_references','hard_envelope','tools',
)
TASK_KEYS=('task_request','file_workspace','completion_requirements','acceptance')
SCHEMA_KEYS=('response_schema','loaded_tool_documentation')
DYNAMIC_KEYS=(
    'policy','current_plan','plan_progress','working_context',
    'last_action_evidence_id','retained_evidence','evidence_details','recent_plan_feedback',
    'history_summary','history','conversation','task_scope','phase','preparation_error',
    'protocol_feedback','required_response_fields','request_settings','tool_loading',
    'current_pause','resume_feedback','diagnostic_only','recovery_instruction',
    'completion_review','current_operation','pending_inputs','current_capture','current_focus','current_observation',
    'attached_image','model_input','controller','budget_remaining',
)
POLICY_RULE_KEYS=('source','hard_boundary','application_policy','tool_selection','key_selection',
                  'window_identity_rule','launch_rule','field_readback','contract','file_locations')


def cache_ordered_context(context):
    order=STABLE_KEYS+TASK_KEYS+SCHEMA_KEYS+DYNAMIC_KEYS
    context=dict(context)
    policy=context.get('policy')
    if isinstance(policy,dict):
        context['policy']={**{key:policy[key] for key in POLICY_RULE_KEYS if key in policy},
                           **{key:value for key,value in policy.items() if key not in POLICY_RULE_KEYS}}
    return {**{key:context[key] for key in order if key in context},
            **{key:value for key,value in context.items() if key not in order}}
