export class ConnectionError extends Error {
  mutation: boolean;
  constructor(mutation: boolean) {
    super(mutation
      ? '与 Agent 服务的连接中断，无法确认本次请求是否已被接收。请恢复连接后先核对任务状态，不要重复提交。'
      : '暂时无法连接 Agent 服务，正在等待恢复连接。');
    this.name='ConnectionError';this.mutation=mutation;
  }
}

// State notifications and polling share one read; mutations never use this.
export function coalescedRead<T>(load:()=>Promise<T>,accept:(value:T)=>void,reject:(error:unknown)=>void){
 let active:Promise<void>|null=null,pending=false;
 function read():Promise<void>{
  if(active){pending=true;return active;}
  active=load().then(accept).catch(reject).finally(()=>{active=null;if(pending){pending=false;void read();}});
  return active;
 }
 return read;
}

export async function api(path:string,body?:unknown){
  const mutation=body!==undefined;
  let response:Response;
  try {
    response=await fetch('/api/'+path,mutation?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
  } catch { throw new ConnectionError(mutation); }
  let data:any;
  try { data=await response.json(); }
  catch { throw Error(mutation?'服务回执不完整，请先核对任务状态，不要重复提交。':'服务返回的数据不完整，请稍后重试。'); }
  if(!response.ok)throw Error(data.detail||'请求失败');
  return data;
}
