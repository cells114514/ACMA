"""Complete response protocol sent as prompt data, plus value-free repair guidance."""
import copy
import json
from collections import Counter


def prompt_schema(schema):
    """Deduplicate the shared memory shape using standard local JSON Schema refs."""
    result=copy.deepcopy(schema)
    choices=result.get('properties',{}).get('decision',{}).get('anyOf',[])
    memories=[c.get('properties',{}).get('working_context') for c in choices]
    if memories and memories[0] and all(m==memories[0] for m in memories) and not result.get('$defs'):
        result['$defs']={'acma_working_context':copy.deepcopy(memories[0])}
        for choice in choices:choice['properties']['working_context']={'$ref':'#/$defs/acma_working_context'}
    for choice in choices:
        properties=choice.get('properties',{})
        if properties.get('tool',{}).get('enum')==['prepare_task'] and '$ref' not in properties.get('arguments',{}):
            result.setdefault('$defs',{})['acma_task_contract']=properties['arguments']
            properties['arguments']={'$ref':'#/$defs/acma_task_contract'}
    # Repeated full argument variants (click/right-click/double-click etc.)
    # share definitions. This changes prompt representation, not validation.
    counts=Counter();nodes={}
    def fingerprint(node):return json.dumps(node,sort_keys=True,separators=(',',':'),ensure_ascii=False)
    def count(node):
        if isinstance(node,list):
            for child in node:count(child)
        elif isinstance(node,dict):
            key=fingerprint(node)
            if len(key)>=160 and '$ref' not in node:counts[key]+=1;nodes[key]=node
            for name,child in node.items():
                if name!='$defs':count(child)
    count(result)
    names={key:'acma_shared_'+str(i) for i,key in enumerate(k for k,n in counts.items() if n>1)}
    shared={}
    def compact(node,defining=None):
        if isinstance(node,list):return [compact(child) for child in node]
        if not isinstance(node,dict):return node
        key=fingerprint(node)
        if key in names and key!=defining:
            name=names[key]
            if name not in shared:shared[name]=compact(node,key)
            return {'$ref':'#/$defs/'+name}
        return {name:(copy.deepcopy(child) if name=='$defs' else compact(child)) for name,child in node.items()}
    result=compact(result)
    if shared:result.setdefault('$defs',{}).update(shared)
    return result


def correction_feedback(error,planning=False,diagnostic_only=False):
    diagnostic=error.diagnostic
    root=diagnostic.get('top_fields',{});decision=diagnostic.get('decision_fields',{})
    actions=[];instructions=[]
    for key in ('tool','arguments','message','working_context'):
        if key not in root:continue
        if key not in decision:
            actions.append({'operation':'move','from':'$.'+key,'to':'$.decision.'+key})
            instructions.append('把根层$.'+key+'移入$.decision.'+key+'，不要放在decision外面。')
        else:
            actions.append({'operation':'remove_duplicate','path':'$.'+key})
            instructions.append('删除根层重复字段$.'+key+'，只保留$.decision.'+key+'。')
    text=str(error)
    if '.completion[' in text and '.label:' in text:
        actions.append({'operation':'fix_completion_condition','constraint':'element_exists/element_geometry require a nonempty real element label'})
        instructions.append('element_exists/element_geometry的label必须为非空真实元素名。不要编造标签；只需核对窗口且尚未知元素名时，选择合适的窗口条件，例如title_contains并给出非空value。')
    if '.arguments.files[' in text:
        actions.append({'operation':'use_basename_only','path':'$.decision.arguments.files'})
        instructions.append('files只填简单文件名，例如p2-desktop.txt，不填acceptance.file_paths里的完整路径；file_equals.label也用文件名。完整路径仅用于对话框输入。keys字段无需声明，可以省略。')
    enum_issues=diagnostic.get('contract_enum_issues',[])
    if '.arguments.keys[' in text:
        actions.append({'operation':'remove_legacy_key_declaration','path':'$.decision.arguments.keys'})
        instructions.append('keys无需声明，可删除这个字段；已接入键盘接口支持的按键/快捷键默认可用。实际调用仍使用press_key.key/modifiers或hotkey.keys的语法。')
    if '.arguments.tools[' in text or any('.tools[' in i['path'] for i in enum_issues):
        from .task_contract import TOOLS
        actions.append({'operation':'use_supported_tools_only','path':'$.decision.arguments.tools','allowed_values':list(TOOLS),'invalid_items':[i for i in enum_issues if '.tools[' in i['path']]})
        instructions.append('所有已接入Agent工具都已开放，任务tools字段可直接省略，不必预先枚举；若保留此字段，只从allowed_values中选择，不提供set_value。')
    if 'unexpected fields expected_current' in text:
        actions.append({'operation':'remove_obsolete_argument','path':'$.decision.arguments.expected_current'})
        instructions.append('删除expected_current；replace_field现在直接全选覆盖，不要求读取或比较旧内容，只传pid、window_id、有效element_token和text。')
    if '.arguments.element_token:' in text:
        actions.append({'operation':'read_fresh_element','tool':'get_window_state'})
        instructions.append('element_token不能为空，也不能编造。先调用get_window_state读取确切目标窗口，再使用新返回的非空引用；激活或操作后旧引用可能已失效。')
    requested=diagnostic.get('requested_tool')
    if 'value outside allowed enum' in text and requested and '.tool:' in text:
        if diagnostic_only:
            actions.append({'operation':'choose_readonly_diagnostic_tool','requested_tool':requested})
            instructions.append('当前原动作结果未知，仅允许当前目录中的只读诊断工具或ask_human。'+requested+'在此阶段不可用，不是说明未加载；不要describe_tool加载它。先核对证据，不能确认时ask_human保留未知状态。')
        else:
            actions.append({'operation':'prepare_before_act' if planning else 'load_tool_documentation','tool':'describe_tool','requested_tool':requested})
            instructions.append('当前仍在准备阶段，先用prepare_task声明本任务所需工具，不直接执行。' if planning else '该工具已接入但详细参数可能尚未加载；先调用describe_tool，arguments={"name":"'+requested+'"}，下一轮按完整参数调用。无需修订任务tools，不能调用未接入工具。')
    if not actions:
        actions.append({'operation':'regenerate_complete_json','reason':'invalid_json_syntax' if diagnostic.get('code')=='invalid_decision_json' else 'schema_validation_failed'})
        instructions.append('重新生成完整合法JSON，检查引号、转义与括号闭合，并逐项遵守response_schema；不要只返回修补片段。')
    return {'validation_error':text,'structure':diagnostic,'action_dispatched':False,
            'repair_actions':actions,'required_root_keys':['decision'],
            'instruction':' '.join(instructions)+' 输入上下文的working_context是已有记忆，输出必须放在decision.working_context。仅生成一条新决策；不得重发先前已提交的操作或扩大权限。'}
