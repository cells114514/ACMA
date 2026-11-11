import React,{useEffect,useState} from 'react';
import {api} from './api';

type Binding={vm_id:string,vm_name:string,guest_user:string,guest_computer:string,guest_workspace:string,connection_directory:string};
type VM={id:string,name:string,state:string,connection_directory:string};
type Config={active:Binding,saved:Binding,revision:string,restart_required:boolean,ssh_material_present:boolean};
export function VMSettings({active}:{active:boolean}){
 const [config,setConfig]=useState<Config|null>(null),[draft,setDraft]=useState<Binding|null>(null),[vms,setVMs]=useState<VM[]>([]),[busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 useEffect(()=>{let live=true;api('vm/config').then(c=>{if(live){setConfig(c);setDraft(c.saved);}}).catch(e=>{if(live)setNotice(String(e));});return()=>{live=false;};},[]);
 async function list(){setBusy(true);setNotice('');try{setVMs((await api('vm/inventory')).vms);setNotice('已读取现有虚拟机列表，未启动或修改虚拟机。');}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 function choose(id:string){const vm=vms.find(v=>v.id.toLowerCase()===id.toLowerCase());if(!vm||!config)return;
  setDraft(id.toLowerCase()===config.active.vm_id.toLowerCase()?{...config.active}:{vm_id:vm.id.toUpperCase(),vm_name:vm.name,guest_user:'',guest_computer:'',guest_workspace:'C:\\ACMA\\Workspace',connection_directory:vm.connection_directory});}
 async function save(e:React.FormEvent){e.preventDefault();if(!config||!draft)return;setBusy(true);setNotice('');try{
  const value=await api('vm/config',{binding:draft,expected_revision:config.revision});setConfig(value);setDraft(value.saved);
  setNotice((value.restart_required?'配置已保存，请从原管理员入口重载服务后使用。':'当前绑定已核对，配置已保存。')+' '+value.connection_check.message);
 }catch(e){setNotice(String(e));}finally{setBusy(false);}}
 const fields:[keyof Binding,string,string][]=[['vm_id','虚拟机ID','从列表选择或填写GUID'],['vm_name','虚拟机名称','与Hyper-V列表一致'],['guest_user','客户机本地账户','只填账户名，不填写密码'],['guest_computer','客户机计算机名','客户机hostname结果'],['guest_workspace','客户机工作目录','客户机绝对盘符路径'],['connection_directory','宿主机SSH资料目录','已有connection.json及固定密钥资料所在目录']];
 return <section className="setting-section"><h3>虚拟机连接</h3><p>选择已有Hyper-V虚拟机并填写身份。SSH主机密钥固定和客户机桥接仍须完成部署；此处不收集密码，也不自动创建或开关虚拟机。</p>
  {config&&<p>当前服务：{config.active.vm_name} · {config.active.vm_id}{config.restart_required?' · 有待重载的配置':''}</p>}
  <button type="button" disabled={busy} onClick={list}>读取虚拟机列表</button>
  {!!vms.length&&<label className="library-field">选择虚拟机<select value={draft?.vm_id.toLowerCase()||''} disabled={busy||active} onChange={e=>choose(e.target.value)}><option value="">请选择</option>{vms.map(v=><option key={v.id} value={v.id.toLowerCase()}>{v.name} · {v.state}</option>)}</select></label>}
  {draft&&<form onSubmit={save}>{fields.map(([name,label,hint])=><label className="library-field" key={name}>{label}<input required maxLength={name==='connection_directory'?1024:260} value={draft[name]} placeholder={hint} disabled={busy||active} onChange={e=>setDraft({...draft,[name]:e.target.value})}/></label>)}<p>配置保存在本机，不加入任务提示词。新VM使用独立执行目录；存在活动任务、可续接任务或未决动作时禁止换绑。保存不改变当前进程，重载后生效。</p><button type="submit" disabled={busy||active}>校验并保存绑定</button></form>}
  {notice&&<p role="status">{notice}</p>}
 </section>;
}
