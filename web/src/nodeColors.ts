// Status colors are reserved; user annotations use a separate fixed palette.
export const statusColors={normal:'#24694f',error:'#953f4a',unverified:'#825e19',neutral:'#34435c'};
export const nodePalette=[{name:'蓝色',color:'#315d99'},{name:'靛蓝',color:'#514c9b'},{name:'紫色',color:'#734c99'},{name:'玫紫',color:'#944678'},{name:'蓝灰',color:'#4c6075'},{name:'石墨',color:'#515565'}];
export function statusColor(status:string){
 if(['completed','verified','confirmed','succeeded','observed'].includes(status))return statusColors.normal;
 if(['failed','error','refused','blocked','needs_human'].includes(status))return statusColors.error;
 if(['unverified','unknown','needs_review'].includes(status))return statusColors.unverified;
 return statusColors.neutral;
}
export function validNodeColor(color:unknown):color is string{return typeof color==='string'&&nodePalette.some(p=>p.color===color);}
export function parseNodeColors(raw:string|null):Record<string,string>{
 try{const value=JSON.parse(raw||'{}');if(!value||typeof value!=='object'||Array.isArray(value))return {};
 return Object.fromEntries(Object.entries(value).slice(0,5000).filter((entry):entry is [string,string]=>entry[0].length<=300&&validNodeColor(entry[1])));
 }catch{return {};}
}
export function nodeColorKey(taskId:string){return 'acma.node-colors.v1:'+taskId;}
