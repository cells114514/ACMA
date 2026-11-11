import {layoutWorkflow,type Workflow} from './workflow.ts';

export function messageTargets(graph:Workflow,messageId:string){
 const visible=new Set(layoutWorkflow(graph).nodes.map(n=>n.id));
 const link=graph.message_links?.find(l=>l.message_id===messageId);
 const ids=[...new Set(link?.node_ids||[])].filter(id=>visible.has(id));
 // Scope fallback is explicit, never an unrelated nearest-time action.
 return ids.length?{node_ids:ids,relation:link!.relation}:{node_ids:visible.has('goal')?['goal']:[],relation:'task'};
}
