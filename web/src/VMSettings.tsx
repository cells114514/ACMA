import React,{useEffect,useState} from 'react';
import {api} from './api';

type Binding={vm_id:string,vm_name:string,guest_user:string,guest_computer:string,guest_workspace:string,connection_directory:string};
type VM={id:string,name:string,state:string,connection_directory:string};
type Config={active:Binding,saved:Binding,revision:string,restart_required:boolean,ssh_material_present:boolean};
type Installation={id?:string,state:string,message?:string,guest_launcher?:string,report?:{completed?:boolean},steps:{message:string,time:number}[]};
export function VMSettings({active}:{active:boolean}){
 const [config,setConfig]=useState<Config|null>(null),[draft,setDraft]=useState<Binding|null>(null),[vms,setVMs]=useState<VM[]>([]),[busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 const [installation,setInstallation]=useState<Installation>({state:'idle',steps:[]});
 const installing=['preparing','copying','installing','waiting_guest','verifying','unknown'].includes(installation.state);
 useEffect(()=>{let live=true;let timer:ReturnType<typeof setTimeout>;async function poll(){try{const value=await api('vm/install');if(live)setInstallation(value);}catch(e){if(live)setNotice(String(e));}if(live)timer=setTimeout(poll,3000);}void poll();return()=>{live=false;clearTimeout(timer);};},[]);
 async function install(){if(!config||!draft)return;setBusy(true);setNotice('');try{setInstallation(await api('vm/install',{binding:draft,expected_revision:config.revision}));}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 async function check(){setBusy(true);try{setInstallation(await api('vm/install/check',{}));}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 useEffect(()=>{let live=true;api('vm/config').then(c=>{if(live){setConfig(c);setDraft(c.saved);}}).catch(e=>{if(live)setNotice(String(e));});return()=>{live=false;};},[]);
 async function list(){setBusy(true);setNotice('');try{setVMs((await api('vm/inventory')).vms);setNotice('已读取现有虚拟机列表，未启动或修改虚拟机。');}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 function choose(id:string){const vm=vms.find(v=>v.id.toLowerCase()===id.toLowerCase());if(!vm||!config)return;
  setDraft(id.toLowerCase()===config.active.vm_id.toLowerCase()?{...config.active}:{vm_id:vm.id.toUpperCase(),vm_name:vm.name,guest_user:'',guest_computer:'',guest_workspace:'C:\\ACMA\\Workspace',connection_directory:vm.connection_directory});}
 async function save(e:React.FormEvent){e.preventDefault();if(!config||!draft)return;setBusy(true);setNotice('');try{
  const value=await api('vm/config',{binding:draft,expected_revision:config.revision});setConfig(value);setDraft(value.saved);
  setNotice((value.restart_required?'配置已保存，请从原管理员入口重载服务后使用。':'当前绑定已核对，配置已保存。')+' '+value.connection_check.message);
 }catch(e){setNotice(String(e));}finally{setBusy(false);}}
 const fields:[keyof Binding,string,string][]=[['vm_id','虚拟机ID','从列表选择或填写GUID'],['vm_name','虚拟机名称','与Hyper-V列表一致'],['guest_user','客户机本地账户','只填账户名，不填写密码'],['guest_computer','客户机计算机名','客户机hostname结果'],['guest_workspace','客户机工作目录','客户机绝对盘符路径'],['connection_directory','宿主机SSH资料目录','已有connection.json及固定密钥资料所在目录']];
 return <section className="setting-section"><h3>虚拟机连接</h3><p>选择已有Hyper-V虚拟机并填写身份。可安装或更新SSH和执行组件；不收集密码，也不自动创建或开关虚拟机。</p>
  {config&&<p>当前服务：{config.active.vm_name} · {config.active.vm_id}{config.restart_required?' · 有待重载的配置':''}</p>}
  <button type="button" disabled={busy} onClick={list}>读取虚拟机列表</button>
  {!!vms.length&&<label className="library-field">选择虚拟机<select value={draft?.vm_id.toLowerCase()||''} disabled={busy||active||installing} onChange={e=>choose(e.target.value)}><option value="">请选择</option>{vms.map(v=><option key={v.id} value={v.id.toLowerCase()}>{v.name} · {v.state}</option>)}</select></label>}
  {draft&&<form onSubmit={save}>{fields.map(([name,label,hint])=><label className="library-field" key={name}>{label}<input required maxLength={name==='connection_directory'?1024:260} value={draft[name]} placeholder={hint} disabled={busy||active||installing} onChange={e=>setDraft({...draft,[name]:e.target.value})}/></label>)}<p>配置保存在本机，不加入任务提示词。新VM使用独立执行目录；存在活动任务、可续接任务或未决动作时禁止换绑。保存不改变当前进程，重载后生效。</p><button type="submit" disabled={busy||active||installing}>校验并保存绑定</button></form>}
  <h4>连接组件</h4><p>请先保存并重载绑定，保持客户机已启动、桌面已登录、Windows更新已结束。当前支持Hyper-V默认交换机和Windows本地管理员账户。已有可信SSH连接时自动更新；首次安装需在客户机内运行生成的安装入口并确认一次管理员提示，随后自动核对身份和连接。安装期间暂停任务派发，不改动登录设置。</p>
  <button type="button" disabled={busy||active||(installing&&!(installation.state==='unknown'&&installation.report?.completed))||!config||config.restart_required||JSON.stringify(draft)!==JSON.stringify(config.saved)} onClick={install}>安装／更新连接组件</button>
  {installation.state!=='idle'&&<div role="status"><p>部署状态：{({preparing:'准备安装包',copying:'复制文件',installing:'安装中',waiting_guest:'等待客户机回执',verifying:'连接验证',succeeded:'已完成',failed:'失败',unknown:'结果待核对'} as Record<string,string>)[installation.state]||installation.state}</p><p>{installation.message}</p>{installation.guest_launcher&&<p>首次安装入口：<code>{installation.guest_launcher}</code></p>}<ol>{installation.steps.map((s,i)=><li key={i}>{s.message}</li>)}</ol>{installation.state==='unknown'&&<button type="button" disabled={busy} onClick={check}>检查原安装结果（不重装）</button>}</div>}
  {notice&&<p role="status">{notice}</p>}
 </section>;
}
