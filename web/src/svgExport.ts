import {kindLabels,graphStatuses,type GraphItem,type GraphLink} from './workflow.ts';
import {statusColor,validNodeColor} from './nodeColors.ts';

export const exportPreferenceKey='acma.svg-embed-screenshots.v1';
export function embedPreference(raw:string|null){return raw!=='false';}
export type ExportNode=GraphItem&{position:{x:number,y:number},height:number};
export function xml(value:unknown){return String(value??'').replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g,'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&apos;'}[c]!));}
function lines(value:string,width=34,max=3){const parts:string[]=[];for(const original of value.split(/\r?\n/)){let line='',size=0;for(const char of original){const n=char.charCodeAt(0)>255?2:1;if(size+n>width){parts.push(line);line='';size=0;}line+=char;size+=n;}parts.push(line);}return parts.slice(0,max).map((p,i)=>i===max-1&&parts.length>max?p+'…':p);}
function text(value:string,x:number,y:number,size:number,fill:string,width=36,max=3){return `<text x="${x}" y="${y}" font-size="${size}" fill="${fill}">${lines(value,width,max).map((line,i)=>`<tspan x="${x}" dy="${i?size*1.5:0}">${xml(line)}</tspan>`).join('')}</text>`;}
export async function screenshotData(ids:string[],fetcher:typeof fetch=fetch){
 const images:Record<string,string>={};let total=0;
 for(const id of new Set(ids)){
  const response=await fetcher('/api/artifacts/'+encodeURIComponent(id),{credentials:'same-origin',redirect:'error'});
  if(!response.ok)throw Error('截图读取失败，导出已取消；可在设置关闭截图后重试。');
  const blob=await response.blob();if(!['image/png','image/jpeg','image/webp'].includes(blob.type))throw Error('截图格式不支持嵌入，导出已取消。');
  total+=blob.size;if(blob.size>20*1024*1024||total>100*1024*1024)throw Error('截图超过导出大小限制；请关闭截图或导出当前展开视图。');
  const bytes=new Uint8Array(await blob.arrayBuffer());let binary='';for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
  images[id]='data:'+blob.type+';base64,'+btoa(binary);
 }
 return images;
}
export function makeSvg({title,nodes,edges,colors={},images={},embed=true,lineColor='#738399',lineWidth=2.3,lineStyle='solid',background='#f2f5f8'}:{title:string,nodes:ExportNode[],edges:GraphLink[],colors?:Record<string,string>,images?:Record<string,string>,embed?:boolean,lineColor?:string,lineWidth?:number,lineStyle?:string,background?:string}){
 if(!nodes.length)throw Error('暂无可导出的流程节点');if(nodes.length>10000)throw Error('流程过大，请使用当前展开视图导出。');
 // Screenshot contact sheets keep every registered image embedded, without
 // turning the entire graph into a bitmap. Make room below each card as needed.
 const placed=nodes.map(n=>({...n,position:{...n.position},height:embed&&n.artifact_ids.length?Math.max(280,n.height):n.height}));
 const bottoms=new Map<number,number>();
 for(const n of [...placed].sort((a,b)=>a.position.y-b.position.y)){
  const x=n.position.x;n.position.y=Math.max(n.position.y,bottoms.get(x)??-Infinity);bottoms.set(x,n.position.y+n.height+64);
 }
 const byId=new Map(placed.map(n=>[n.id,n]));
 let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
 function include(x:number,y:number){if(!Number.isFinite(x)||!Number.isFinite(y))throw Error('节点位置无效，导出已取消');minX=Math.min(minX,x);minY=Math.min(minY,y);maxX=Math.max(maxX,x);maxY=Math.max(maxY,y);}
 for(const n of placed){include(n.position.x,n.position.y);include(n.position.x+286,n.position.y+n.height);}
 const routes=edges.flatMap(e=>{const a=byId.get(e.source),b=byId.get(e.target);if(!a||!b)return [];
  const vertical=['evidence','rejection','branch','local_flow','local_branch','feedback'].includes(e.kind),x1=a.position.x+(vertical?143:286),y1=a.position.y+(vertical?a.height:a.height/2),x2=b.position.x+(vertical?143:0),y2=b.position.y+(vertical?0:b.height/2);
  const gap=Math.max(40,Math.abs(vertical?y2-y1:x2-x1)*.5),cx1=vertical?x1:x1+gap,cy1=vertical?y1+gap:y1,cx2=vertical?x2:x2-gap,cy2=vertical?y2-gap:y2;
  include(cx1,cy1);include(cx2,cy2);if(e.label&&e.kind!=='timeline')include((x1+x2)/2+168,(y1+y2)/2+7);
  return [{e,x1,y1,x2,y2,path:`M${x1},${y1} C${cx1},${cy1} ${cx2},${cy2} ${x2},${y2}`}];
 });
 minX-=48;minY-=100;const width=maxX-minX+48,height=maxY-minY+48;
 const used=[...new Set(embed?placed.flatMap(n=>n.artifact_ids):[])];
 const imageIds=new Map(used.map((id,i)=>[id,'shot-'+i]));
 if(embed)for(const id of used)if(!/^data:image\/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(images[id]||''))throw Error('截图数据不完整，导出已取消。');
 let out=`<?xml version="1.0" encoding="UTF-8"?><svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="${minX} ${minY} ${width} ${height}" role="img"><title>${xml(title)}</title><desc>ACMA任务流程图；节点、文字与连线为矢量，截图为内嵌原始图片。状态以标签为准。</desc><defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 Z" fill="${xml(lineColor)}"/></marker>`;
 for(const id of used)out+=`<image id="${imageIds.get(id)}" width="256" height="96" preserveAspectRatio="xMidYMid meet" href="${images[id]}"/>`;
 out+=`</defs><rect x="${minX}" y="${minY}" width="${width}" height="${height}" fill="${xml(background)}"/><g font-family="Segoe UI,Microsoft YaHei,Arial,sans-serif">`;
 out+=text(title,minX+30,minY+35,18,'#22354b',Math.max(12,Math.floor((width-60)/9)),2);
 for(const {e,x1,y1,x2,y2,path} of routes){
  const dash=e.planned||lineStyle==='dashed'?'6 6':lineStyle==='dotted'?'1 5':'none';
  out+=`<path d="${path}" fill="none" stroke="${xml(lineColor)}" stroke-width="${lineWidth}" stroke-dasharray="${dash}" marker-end="url(#arrow)"/>`;
  if(e.label&&e.kind!=='timeline')out+=text(e.label,(x1+x2)/2+8,(y1+y2)/2-8,10,'#43576d',32,1);
 }
 for(const n of placed){const {x,y}=n.position,state=statusColor(n.status),fill=validNodeColor(colors[n.id])?colors[n.id]:state;
  out+=`<g data-node-id="${xml(n.id)}"><title>${xml(n.title+'\n'+n.summary)}</title><rect x="${x}" y="${y}" width="286" height="${n.height}" rx="12" fill="${fill}"/>`;
  out+=text(kindLabels[n.kind]||n.kind,x+14,y+22,10,'#fff',20,1);
  out+=`<rect x="${x+152}" y="${y+8}" width="122" height="23" rx="5" fill="${state}" stroke="#ffffff80"/>`+text(graphStatuses[n.status]||n.status,x+159,y+23,9,'#fff',25,1);
  out+=text(n.title,x+14,y+54,14,'#fff',32,2)+text(n.summary||'等待真实执行记录',x+14,y+99,10,'#f0f4fa',44,3);
  if(n.step_stats)out+=text(`${n.step_stats.operations} 次操作 · 工具累计 ${n.step_stats.seconds.toFixed(1)}s`,x+14,y+155,10,'#fff',44,1);
  if(embed&&n.artifact_ids.length){const cols=Math.ceil(Math.sqrt(n.artifact_ids.length)),rows=Math.ceil(n.artifact_ids.length/cols),w=256/cols,h=96/rows;
   n.artifact_ids.forEach((id,i)=>{out+=`<svg x="${x+14+i%cols*w}" y="${y+n.height-126+Math.floor(i/cols)*h}" width="${w}" height="${h}" viewBox="0 0 256 96"><use href="#${imageIds.get(id)}"/></svg>`;});
  }
  out+=text(n.event_time||n.source||'',x+14,y+n.height-12,9,'#f0f4fa',42,1)+'</g>';
 }
 return out+'</g></svg>';
}
