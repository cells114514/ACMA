export type RouteStep={id:string,title:string,status:string,revision:number,created_revision?:number,route_order?:number};
export const routeColors=['#477bc7','#ef565e','#e6a23b','#9b78d5','#39a587','#d576ab'];
export function routeNodes<T extends RouteStep>(steps:T[]){
 return [...steps].sort((a,b)=>(a.route_order??steps.indexOf(a))-(b.route_order??steps.indexOf(b))).map(s=>{
  const revision=s.created_revision??1;
  return {...s,routeRevision:revision,color:routeColors[(Math.max(1,revision)-1)%routeColors.length],inserted:revision>1};
 });
}
export function routeOffsets(nodes:{inserted:boolean}[]){
 let value=0;return nodes.map((node,index)=>{if(index)value+=node.inserted&&nodes[index-1].inserted?48:node.inserted||nodes[index-1].inserted?68:160;return value;});
}
export function curvePoint(y:number,height:number,width:number){
 const h=Math.max(1,height),p=Math.max(0,Math.min(1,y/h));
 const focus=Math.max(0,1-Math.abs(2*p-1));
 const edge=Math.min(130,Math.max(34,width*.18)),bulge=Math.min(80,width*.12);
 return {x:edge+4*bulge*p*(1-p),focus,scale:.55+.85*focus,edge,bulge};
}
export type RouteAppearance={route_width:number,route_color:string,route_style:string,route_background:string,route_pattern:string,route_pattern_color:string,route_pattern_size:number,route_pattern_opacity:number};
export function curveStroke(appearance:RouteAppearance){
 const width=appearance.route_width;
 return {stroke:appearance.route_color==='auto'?'var(--ink)':appearance.route_color,strokeWidth:width,
  strokeDasharray:appearance.route_style==='dashed'?`${width*3} ${width*2}`:appearance.route_style==='dotted'?`.01 ${width*2.6}`:'none',strokeLinecap:'round' as const};
}
export function routeBackground(appearance:RouteAppearance){
 const raw=appearance.route_pattern_color==='auto'?'var(--line)':appearance.route_pattern_color;
 const color=`color-mix(in srgb, ${raw} ${appearance.route_pattern_opacity*100}%, transparent)`;
 const pattern=appearance.route_pattern;
 return {backgroundColor:appearance.route_background==='auto'?'var(--bg)':appearance.route_background,
  backgroundImage:pattern==='dots'?`radial-gradient(circle, ${color} 1px, transparent 1.2px)`:pattern==='grid'?`linear-gradient(${color} 1px, transparent 1px), linear-gradient(90deg, ${color} 1px, transparent 1px)`:pattern==='diagonal'?`repeating-linear-gradient(135deg, ${color} 0, ${color} 1px, transparent 1px, transparent ${appearance.route_pattern_size}px)`:'none',
  backgroundSize:pattern==='diagonal'?'auto':`${appearance.route_pattern_size}px ${appearance.route_pattern_size}px`};
}
