"""Host-owned VM configuration, applied only when the service restarts."""
import hashlib
import ipaddress
import json
import ntpath
import os
from pathlib import Path
import re
import subprocess
import uuid

ROOT=Path(__file__).resolve().parents[2]
PATH=ROOT/'configs/guest.local.json'
DEFAULTS={'vm_id':'00000000-0000-0000-0000-000000000001','vm_name':'ACMA','guest_user':'guestuser',
          'guest_computer':'ACMA-GUEST','guest_workspace':r'C:\Users\guestuser\Desktop\ACMA-P1-Workspace',
          'connection_directory':str(ROOT/'runtime/p1-connection')}


def validate(value):
    if not isinstance(value,dict) or set(value)!=set(DEFAULTS):raise ValueError('虚拟机配置字段不完整或包含未知字段')
    if any(not isinstance(v,str) or not v.strip() or len(v)>1024 or any(c in v for c in '\r\n\0') for v in value.values()):raise ValueError('虚拟机配置须为非空单行文字')
    out={k:v.strip() for k,v in value.items()}
    try:out['vm_id']=str(uuid.UUID(out['vm_id'])).upper()
    except ValueError:raise ValueError('虚拟机ID须为有效GUID') from None
    if len(out['vm_name'])>120 or len(out['guest_user'])>64 or out['guest_user'].startswith('-') or any(c in out['guest_user'] for c in '\\/@:'):raise ValueError('请输入虚拟机名称和客户机本地账户名称')
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,62}',out['guest_computer']):raise ValueError('客户机计算机名格式无效')
    p=out['guest_workspace'].replace('/','\\')
    if not re.match(r'^[A-Za-z]:\\',p) or '..' in p.split('\\'):raise ValueError('客户机工作目录须为绝对盘符路径')
    out['guest_workspace']=p.rstrip('\\')
    directory=Path(out['connection_directory']).expanduser()
    if not directory.is_absolute() or '..' in directory.parts:raise ValueError('SSH资料目录须为宿主机绝对路径')
    out['connection_directory']=str(directory.resolve())
    return out


def load(path=None):
    p=Path(path or PATH)
    if not p.exists():return dict(DEFAULTS)
    if p.stat().st_size>16384:raise ValueError('虚拟机配置文件过大')
    return validate(json.loads(p.read_text(encoding='utf-8-sig')))


ACTIVE=load()


def current():return dict(ACTIVE)


def runtime_path(kind):
    if ACTIVE['vm_id'].upper()==DEFAULTS['vm_id'].upper():
        return ROOT/'runtime'/({'queue':'p1-control','operations':'vm-operations'}[kind])
    return ROOT/'runtime/guests'/ACTIVE['vm_id'].lower()/kind


def revision(value):return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def status(path=None):
    saved=load(path)
    return {'active':current(),'saved':saved,'revision':revision(saved),'restart_required':saved!=ACTIVE,
            'ssh_material_present':(Path(saved['connection_directory'])/'connection.json').is_file()}


def inventory():
    if os.name!='nt':raise ValueError('虚拟机列表需要Windows宿主机与Hyper-V管理组件')
    ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    result=subprocess.run([str(ps),'-NoProfile','-NonInteractive','-File',str(ROOT/'scripts/list_host_vms.ps1')],
        capture_output=True,timeout=12,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode or len(result.stdout)>262144:raise ValueError('无法读取Hyper-V列表，请从原管理员入口启动服务后重试')
    rows=json.loads(result.stdout.decode('utf-8-sig'))
    if not isinstance(rows,list):raise ValueError('虚拟机列表回执格式无效')
    return rows


def check_connection(binding):
    directory=Path(binding['connection_directory']);p=directory/'connection.json'
    if not p.exists():return {'ready':False,'message':'尚无SSH绑定资料，可先保存虚拟机身份；桌面和命令操作仍需完成桥接部署。'}
    if p.stat().st_size>65536:raise ValueError('SSH绑定资料过大')
    c=json.loads(p.read_text(encoding='utf-8-sig'))
    if any(c.get(k)!=v for k,v in {'status':'pinned','vm_id':binding['vm_id'],'computer':binding['guest_computer'],'user':binding['guest_user']}.items()):raise ValueError('SSH资料中的VM、账户或计算机名与当前填写不一致')
    if not re.fullmatch(r'S-1-5-21-\d+-\d+-\d+-\d+',str(c.get('user_sid',''))):raise ValueError('SSH资料缺少固定的客户机用户SID')
    address=ipaddress.ip_address(c['address'])
    if address.version!=4 or not address.is_private or address.is_loopback or address.is_link_local or str(address)==c.get('host_address'):raise ValueError('SSH资料必须指向客户机私有IPv4，不能指向宿主机')
    for name in ('key','known_hosts','ssh_config'):
        material=Path(c.get(name,''))
        if not material.is_absolute() or not material.resolve().is_relative_to(directory.resolve()) or not material.is_file():raise ValueError('SSH资料中的文件须存在且位于同一资料目录内')
    known=Path(c['known_hosts'])
    if known.stat().st_size>65536:raise ValueError('SSH主机密钥固定文件过大')
    if known.read_text(encoding='utf-8').strip()!=f"acma-{binding['vm_id'].lower()} {c.get('host_key')}":raise ValueError('SSH主机密钥固定内容与绑定不一致')
    return {'ready':True,'message':'本地SSH资料及固定身份一致；未联网执行命令，客户机在线状态需正常连接时确认。'}


def save(value,expected_revision,path=None,enumerate_vms=None):
    p=Path(path or PATH);old=load(p)
    if expected_revision!=revision(old):raise ValueError('虚拟机设置已变化，请刷新后重试')
    binding=validate(value)
    rows=(enumerate_vms or inventory)()
    if not any(str(r.get('id','')).upper()==binding['vm_id'] and r.get('name')==binding['vm_name'] for r in rows):raise ValueError('虚拟机ID与名称未匹配宿主机列表，请重新选择')
    checked=check_connection(binding)
    p.parent.mkdir(parents=True,exist_ok=True);temp=p.with_suffix('.new')
    temp.write_text(json.dumps(binding,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(temp,p)
    return {**status(p),'connection_check':checked}
