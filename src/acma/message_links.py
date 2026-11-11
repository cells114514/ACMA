"""Message-to-graph provenance. Never use timestamp proximity as identity."""


def associate(graph, messages, records, task):
    nodes={n['id']:n for n in graph['nodes']}
    links=[]
    responses={r['seq']:r for r in records if r['kind']=='model_response'}
    summary=(task.get('result') or {}).get('summary')
    if isinstance(summary,dict):summary=summary.get('text')
    for message in messages:
        targets=[];relation='task';seq=message.get('source_event_seq');step=message.get('step_id')
        # Old histories have no origin column. Only a unique exact response
        # text may recover it; repeated generic text stays task-scoped.
        if seq is None and message['role']=='assistant':
            matches=[r for r in responses.values() if r['value'].get('text')==message['text']]
            if len(matches)==1:seq=matches[0]['seq']
        if seq in responses:
            record=responses[seq];step=step or record.get('step_id')
            targets=[n['id'] for n in nodes.values() if n['kind']=='decision' and n.get('event_seq')==seq]
            calls=record['value'].get('tool_calls') or []
            names={c.get('name') for c in calls}
            if not targets and 'create_plan' in names:
                call_ids={c.get('id') for c in calls if c.get('name')=='create_plan'}
                results=[r for r in records if r['kind']=='native_tool_result' and
                         str(r['value'].get('call_id','')).rsplit(':',1)[-1] in call_ids and
                         (r['value'].get('result') or {}).get('accepted')]
                for result in results:
                    plans=[n for n in nodes.values() if n['kind'] in {'plan','replan'} and seq<n.get('event_seq',0)<result['seq']]
                    if len(plans)==1:targets.append(plans[0]['id'])
            if targets:relation='event'
        if message.get('link_kind')=='summary' or (summary and message['text']==summary and message['role']=='assistant'):
            if 'outcome' in nodes:targets=['outcome'];relation='outcome'
        if not targets and step and 'step:'+step in nodes:targets=['step:'+step];relation='step'
        if not targets and 'goal' in nodes:targets=['goal']
        # Expand the exact model decision to all tool actions from that
        # response (including multiple calls), then their own evidence.
        related=list(targets)
        for _ in range(3):
            for edge in graph['edges']:
                if edge['source'] not in related:continue
                target=nodes.get(edge['target'])
                if not target:continue
                allowed=(nodes[edge['source']]['kind']=='decision' and target['kind'] in {'action','observation','attempt'}) or (
                    nodes[edge['source']]['kind']=='attempt' and target['kind'] in {'action','observation'}) or (
                    nodes[edge['source']]['kind'] in {'action','observation'} and target['kind']=='evidence')
                if relation=='event' and allowed and target['id'] not in related:related.append(target['id'])
        links.append({'message_id':message['id'],'node_ids':related,'relation':relation})
        for identifier in related:nodes[identifier].setdefault('message_ids',[]).append(message['id'])
    return {**graph,'message_links':links}
