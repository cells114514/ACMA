import {createElement as h} from 'react';

export type UsageBucket={input_tokens:number,output_tokens:number,total_tokens:number,cached_input_tokens:number,cache_measured_input_tokens:number,cache_measured_calls:number,model_calls:number,cache_hit_rate:number|null};
export type Usage=UsageBucket&{main_task?:UsageBucket,skill_learning?:UsageBucket};

export function UsageMetrics({usage}:{usage?:Usage}){
 const rate=(label:string,bucket?:UsageBucket)=>h('span',{
  key:label,title:(label==='主任务命中率'?'含规划、执行、验收、摘要及上下文压缩；不含技能整理。':'含自动及手动技能整理。')+(bucket?`缓存计量覆盖 ${bucket.cache_measured_calls}/${bucket.model_calls} 次请求；命中输入 ${bucket.cached_input_tokens.toLocaleString()} / 已计量输入 ${bucket.cache_measured_input_tokens.toLocaleString()} token；未报告缓存计量的请求不计入分母`:'尚无此类缓存计量')
 },label+' '+(bucket?.cache_hit_rate==null?'—':(bucket.cache_hit_rate*100).toFixed(1)+'%'));
 return h('div',{className:'dock-metrics'},
  h('span',{title:`保留历史中全部模型用量：输入 ${usage?.input_tokens.toLocaleString()||0}，输出 ${usage?.output_tokens.toLocaleString()||0}；包含主任务、摘要、上下文压缩和技能整理`},`累计 ${usage?.total_tokens.toLocaleString()||0} token`),
  rate('主任务命中率',usage?.main_task),rate('技能整理命中率',usage?.skill_learning));
}
