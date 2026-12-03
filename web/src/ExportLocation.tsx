import React,{useEffect,useState} from 'react';
type ExportSettings={directory:string,askWhere:boolean,lastFile:string|null};
declare global {interface Window {acmaExports?:{getSettings:()=>Promise<ExportSettings>,chooseDirectory:()=>Promise<ExportSettings>,setAskWhere:(value:boolean)=>Promise<ExportSettings>,openDirectory:()=>Promise<ExportSettings>}}}
export function ExportLocation(){
 const bridge=window.acmaExports;
 const [value,setValue]=useState<ExportSettings|null>(null),[busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 useEffect(()=>{if(bridge)bridge.getSettings().then(setValue).catch(e=>setNotice(String(e)));},[bridge]);
 async function perform(action:()=>Promise<ExportSettings>){setBusy(true);setNotice('');try{setValue(await action());}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 if(!bridge)return <section className="setting-section"><h3>导出位置</h3><p>网页端的保存位置由浏览器下载设置决定，通常为“下载”文件夹；可在浏览器中开启每次下载询问保存位置。新版桌面版可在此选择固定目录。</p></section>;
 return <section className="setting-section"><h3>导出位置</h3><label className="library-field">默认导出目录<input readOnly value={value?.directory||'正在读取…'}/></label><div className="library-actions"><button disabled={busy} onClick={()=>perform(bridge.chooseDirectory)}>选择目录</button><button disabled={busy||!value} onClick={()=>perform(bridge.openDirectory)}>打开目录</button></div><label className="setting-row">每次导出时询问保存位置<input type="checkbox" disabled={busy||!value} checked={value?.askWhere??true} onChange={e=>perform(()=>bridge.setAskWhere(e.target.checked))}/></label><p>默认使用系统“下载”文件夹并询问保存位置。关闭询问后保存到选定目录；同名文件自动编号，保留原文件。</p>{value?.lastFile&&<label className="library-field">最近保存的文件<input readOnly value={value.lastFile}/></label>}{notice&&<p role="status">{notice}</p>}</section>;
}
