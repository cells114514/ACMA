"""Host-owned, single-flight bridge deployment. Never exposed as a model tool."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.request
import uuid

from . import vm_binding as vm

ROOT=vm.ROOT
ZIP_SHA='5edaa74d0afa1b55a9668dbc4f32736507bd2bd4d75b18ca1dc8881bb12402b5'
DRIVER_SHA='ffa58d88779ee219304b0c307f4cfa970fe822f830c6ecf9254eda5c29e22bf2'
ASSETS={'guest_cua_ssh_entry.ps1':'ssh-entry.ps1','guest_command_worker.ps1':'command-worker.ps1',
        'guest_command_runner.cs':'command-runner.cs','guest_bridge_install.ps1':'install.ps1'}
LIVE={'preparing','copying','installing','waiting_guest','verifying','unknown'}


def administrator():
    if os.name!='nt':return False
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def run(argv,timeout=30):
    p=subprocess.run(argv,capture_output=True,timeout=timeout,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if p.returncode:raise ValueError(p.stderr.decode('utf-8',errors='replace')[-3000:] or '部署子进程失败')
    return p.stdout.decode('utf-8-sig')


def host(stage,mode):
    ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    return json.loads(run([str(ps),'-NoProfile','-NonInteractive','-File',str(ROOT/'scripts/host_bridge_install.ps1'),
                          '-StageDirectory',str(stage),'-Mode',mode],120 if mode=='Stage' else 15))


def download(url,path,digest=None):
    if path.is_file() and digest and hashlib.sha256(path.read_bytes()).hexdigest()==digest:return
    temp=path.with_suffix('.download')
    try:
        with urllib.request.urlopen(url,timeout=45) as response,temp.open('wb') as out:
            size=0
            while chunk:=response.read(1024*1024):
                size+=len(chunk)
                if size>50*1024*1024:raise ValueError('固定安装包超过大小限制')
                out.write(chunk)
        if digest and hashlib.sha256(temp.read_bytes()).hexdigest()!=digest:raise ValueError('安装包摘要不匹配，未复制到客户机')
        os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)


class Installer:
    def __init__(self,directory=None):
        self.directory=Path(directory or ROOT/'runtime/bridge-install');self.lock=threading.RLock();self.thread=None
    def status(self):
        p=self.directory/'last.json'
        if not p.exists():return {'state':'idle','steps':[]}
        value=json.loads(p.read_text(encoding='utf-8'))
        # An older forced entry can explicitly reject an unknown operation before
        # launching anything. Correlate its exact reply with the host dispatch
        # audit; retain the raw journal, never invent a guest installation report.
        if value['state']=='unknown' and value.get('mode')=='update' and not value.get('command_id'):
            prefix='SSH/guest exit 1: '
            try:
                reply=json.loads(value.get('message','')[len(prefix):]) if value.get('message','').startswith(prefix) else {}
                request_id=reply.get('request_id','')
                if len(request_id)==32 and all(c in '0123456789abcdef' for c in request_id) and reply.get('error')=='Operation not allowed' and reply.get('outcome')=='not_confirmed_no_automatic_retry':
                    audit=json.loads((ROOT/'artifacts/p1/connection'/(request_id+'.audit.json')).read_text(encoding='utf-8'))
                    if audit.get('request_id')==request_id and audit.get('operation')=='maintenance_start' and audit.get('state')=='failed_or_unknown_no_retry':
                        return {**value,'state':'failed','message':'旧版维护接口明确拒绝了请求，本轮安装未启动；可更新入口后重试。','preflight_refused':True}
            except (ValueError,OSError,TypeError):pass
        if value['state'] in LIVE-{'unknown'} and not (self.thread and self.thread.is_alive()):
            value={**value,'state':'unknown','message':'部署进程已中断；只检查原安装回执，不会重新安装。'}
        return value
    def busy(self):return self.status()['state'] in LIVE
    def update(self,**fields):
        with self.lock:
            p=self.directory/'last.json';value=json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
            value.update(fields);value['updated_at']=time.time()
            temp=p.with_suffix('.tmp');temp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(temp,p)
    def step(self,label,state):
        self.update(state=state,message=label,steps=[*self.status().get('steps',[]),{'message':label,'time':time.time()}])
    def start(self,binding,revision):
        with self.lock:
            previous=self.status()
            if self.busy() and not (previous['state']=='unknown' and (previous.get('report') or {}).get('completed') is True):raise ValueError('已有部署未确认结束，请检查原回执，不要重复安装')
            saved=vm.status()
            if revision!=saved['revision'] or binding!=saved['saved'] or binding!=saved['active']:raise ValueError('请先保存并重载当前虚拟机绑定，再安装组件')
            vm.validate(binding)
            if not administrator():raise ValueError('安装需要宿主机管理员权限，请从原管理员入口启动ACMA；尚未复制或执行安装')
            if not any(str(r['id']).upper()==binding['vm_id'] and r['name']==binding['vm_name'] and r['state']=='Running' for r in vm.inventory()):raise ValueError('目标虚拟机须已启动；安装器不会自动开机')
            self.directory.mkdir(parents=True,exist_ok=True)
            identifier=uuid.uuid4().hex
            self.update(id=identifier,state='preparing',message='正在准备安装包',steps=[],guest_launcher=None,command_id=None,report=None,mode='update' if saved['ssh_material_present'] else 'install',started_at=time.time(),binding_revision=revision)
            self.thread=threading.Thread(target=self.work,args=(dict(binding),identifier),daemon=True,name='acma-bridge-install');self.thread.start()
            return self.status()
    def check(self):
        with self.lock:
            value=self.status()
            if self.thread and self.thread.is_alive():return value
            if value['state']!='unknown':return value
            if vm.revision(vm.current())!=value.get('binding_revision'):raise ValueError('安装时的虚拟机绑定已变化，不能收取回执')
            self.thread=threading.Thread(target=self.observe,args=(vm.current(),value['id']),daemon=True);self.thread.start()
            return self.status()
    def work(self,binding,identifier):
        stage=self.directory/identifier;stage.mkdir()
        try:
            directory=Path(binding['connection_directory']);directory.mkdir(parents=True,exist_ok=True)
            key=directory/'controller_ed25519'
            existing=directory/'connection.json'
            if existing.exists():
                vm.check_connection(binding);key=Path(json.loads(existing.read_text(encoding='utf-8-sig'))['key'])
            elif not key.exists():
                run(['ssh-keygen.exe','-q','-t','ed25519','-N','','-C','acma-'+binding['vm_id'].lower()+'-controller','-f',str(key)])
            if not key.with_suffix(key.suffix+'.pub').is_file():raise ValueError('专用公钥缺失；保留现有私钥，不自动替换')
            cache=self.directory/'cache';cache.mkdir(exist_ok=True)
            self.step('准备固定版本 Cua Driver 0.38.0（校验摘要和发布者签名）','preparing')
            archive=cache/'cua-driver.zip'
            download('https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.38.0/cua-driver-rs-0.38.0-windows-x86_64-binary.zip',archive,ZIP_SHA)
            import shutil
            shutil.copyfile(archive,stage/'cua-driver.zip')
            download('https://raw.githubusercontent.com/trycua/cua/85e2b1318bd77ccf3cfa88ccdf875a4bb7eaed19/LICENSE.md',stage/'LICENSE.md')
            for source,destination in ASSETS.items():shutil.copyfile(ROOT/'scripts'/source,stage/destination)
            files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in stage.iterdir() if p.is_file()}
            public=key.with_suffix(key.suffix+'.pub').read_text().split()
            if len(public)<2 or public[0]!='ssh-ed25519':raise ValueError('专用公钥类型不匹配')
            setup={'id':identifier,'update':existing.exists(),'binding':{k:v for k,v in binding.items() if k!='connection_directory'},'public_key':' '.join(public[:2])+' acma-'+binding['vm_id'].lower()+'-controller',
                   'driver_sha256':DRIVER_SHA,'files':files}
            (stage/'setup.json').write_text(json.dumps(setup,ensure_ascii=False),encoding='utf-8')
            self.step('正在复制安装文件到指定客户机','copying')
            result=host(stage,'Stage')
            # Host-generated metadata contains gateway and exact guest destination, never a password.
            self.update(guest_launcher=result['launcher'])
            if existing.exists():
                self.step('通过已固定身份的 SSH 连接执行一次安装／更新','installing')
                from .control import GuestBackend
                backend=GuestBackend();backend.own_input(True);backend.prepare_transport()
                reply=backend.request('maintenance_start',arguments={'install_id':identifier})
                if reply.get('requires_guest_elevation'):
                    self.step('首次启用自动维护需要一次客户机管理员确认：请运行 '+result['launcher']+'；确认后后续更新可自动执行。','waiting_guest')
            else:self.step('首次安装：请在客户机内运行 '+result['launcher']+' 并确认管理员提示；随后自动验证','waiting_guest')
            self.observe(binding,identifier)
        except Exception as error:
            # Once copied, a local/remote installer might still be running.
            state='unknown' if self.status().get('guest_launcher') else 'failed'
            self.update(state=state,message=str(error)[:3000])
    def observe(self,binding,identifier):
        stage=self.directory/identifier
        report=None
        try:
            message=self.status().get('message','')
            self.update(state='waiting_guest',message=message if '首次启用' in message else '等待原安装回执；不会重复执行安装')
            deadline=time.monotonic()+900
            backend=None
            while time.monotonic()<deadline:
                result=host(stage,'Read')
                if result.get('report'):
                    report=result['report']
                    if report.get('id')!=identifier:raise ValueError('安装回执编号不匹配')
                    if not report.get('completed'):self.update(state='failed',message=report.get('error','客户机安装失败'),report=report);return
                    self.step('安装完成，正在核对固定身份、SSH 和执行组件','verifying')
                    self.verify(binding,stage,report)
                    self.update(state='succeeded',message='安装／更新完成，SSH、命令组件和桌面服务均已验证',report=report);return
                command_id=self.status().get('command_id')
                if command_id:
                    if backend is None:
                        from .control import GuestBackend
                        backend=GuestBackend();backend.own_input(True)
                    command=backend.request('command_status',arguments={'job_id':command_id}).get('command',{})
                    try:output=json.loads(command.get('stdout',''))
                    except ValueError:output={}
                    if output.get('requires_guest_elevation'):
                        self.update(message='首次启用自动维护需要一次客户机管理员确认：请运行 '+self.status()['guest_launcher']+'；确认后后续更新可自动执行。')
                    if command.get('state') in {'failed','timed_out','stopped','refused'}:
                        # A publisher can fail after writing its local journal. Read that
                        # original journal once; this command never executes an installer.
                        recovered=self.read_journal(backend,stage,identifier)
                        if recovered and recovered.get('id')==identifier:
                            if recovered.get('completed'):
                                self.verify(binding,stage,recovered);self.update(state='succeeded',message='安装／更新完成，连接验证通过',report=recovered)
                            else:self.update(state='failed',message=recovered.get('error','安装失败'),report=recovered)
                            return
                        detail=command.get('error') or command.get('stderr') or command.get('state')
                        self.update(state='unknown',message='原安装进程已停止，但尚无完整安装回执：'+str(detail)[:1200]+'；不会重新安装。');return
                time.sleep(5)
            self.update(state='unknown',message='等待安装回执超时；可检查原回执，不会重新运行安装。')
        except Exception as error:self.update(state='unknown',message=str(error)[:3000],report=report)
    def read_journal(self,backend,stage,identifier):
        marker=stage/'journal-read.json'
        if not marker.exists():
            job=uuid.uuid4().hex;marker.write_text(json.dumps({'id':job}),encoding='utf-8')
            # Legacy journal name supports recovery of the first v1 deployment.
            folder=r'C:\ProgramData\ACMA-Setup'+'\\'+identifier
            script="$p='"+folder+"'; $f=Join-Path $p 'result-"+identifier+".json'; if(-not(Test-Path -LiteralPath $f)){$f=Join-Path $p 'result.json'}; Get-Content -LiteralPath $f -Raw -Encoding UTF8"
            backend.request('command_start',arguments={'job_id':job,'script':script,'cwd':vm.current()['guest_workspace'],'timeout_ms':10000,'output_limit':8192})
        job=json.loads(marker.read_text())['id']
        for _ in range(20):
            result=backend.request('command_status',arguments={'job_id':job}).get('command',{})
            if result.get('state')=='succeeded':
                try:return json.loads(result.get('stdout',''))
                except ValueError:return None
            if result.get('state') in {'failed','timed_out','stopped','refused'}:return None
            time.sleep(.25)
        return None
    def verify(self,binding,stage,report):
        from .control import GuestBackend
        import re
        setup=json.loads((stage/'setup.json').read_text(encoding='utf-8-sig'))
        if report.get('vm_id')!=binding['vm_id'] or report.get('computer')!=binding['guest_computer'] or report.get('user')!=binding['guest_user'] or not re.fullmatch(r'S-1-5-21-\d+-\d+-\d+-\d+',str(report.get('user_sid',''))):raise ValueError('客户机安装身份不匹配')
        expected={name:setup['files'][name] for name in ('ssh-entry.ps1','command-worker.ps1','command-runner.cs')}
        if report.get('files')!=expected or report.get('driver_sha256')!=DRIVER_SHA:raise ValueError('客户机安装文件回读摘要不匹配')
        for field in ('address','host_address'):
            address=ipaddress.ip_address(report[field])
            if address.version!=4 or not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified:raise ValueError('安装回执网络地址无效')
        if report['address']==report['host_address'] or not re.fullmatch(r'ssh-ed25519 AAAA[A-Za-z0-9+/=]+(?: [^\r\n]+)?',report['host_key']):raise ValueError('SSH主机身份无效')
        directory=Path(binding['connection_directory']);old=directory/'connection.json'
        new_connection=not old.exists()
        if old.exists():
            config=json.loads(old.read_text(encoding='utf-8-sig'))
            if config['host_key'].split()[:2]!=report['host_key'].split()[:2] or config['user_sid']!=report['user_sid']:raise ValueError('原固定SSH身份发生变化，拒绝自动替换')
        else:
            config={**{k:report[k] for k in ('vm_id','computer','user','user_sid')},'status':'pinned','key':str(directory/'controller_ed25519'),
                    'known_hosts':str(directory/'known_hosts'),'ssh_config':str(directory/'ssh_config'),'host_key':report['host_key']}
            # Do not overwrite unknown preexisting trust files.
            for name in ('known_hosts','ssh_config'):
                if Path(config[name]).exists():raise ValueError('已有未绑定的SSH资料，请先核对，未覆盖')
            config['known_hosts']=str(stage/'known_hosts');config['ssh_config']=str(stage/'ssh_config')
            Path(config['known_hosts']).write_text('acma-'+binding['vm_id'].lower()+' '+config['host_key']+'\n',encoding='utf-8')
            Path(config['ssh_config']).write_text('Host *\n    LogLevel ERROR\n',encoding='utf-8')
        if setup.get('control_mac'):
            if (report['host_address'], report['address']) != ('192.168.250.1', '192.168.250.2'):
                raise ValueError('Fixed control link address mismatch')
            config['network_mode'] = 'internal_static'
        else:
            config.pop('network_mode', None)
        config.update(address=report['address'],host_address=report['host_address'])
        backend=GuestBackend();backend.own_input(True)
        health=backend.remote.request(config,'health',health_timeout=10)
        caps=backend.remote.request(config,'command_capabilities')
        # Preserve full evidence privately; desktop readiness needs an actual successful driver response.
        (stage/'verification.json').write_text(json.dumps({'health':health,'capabilities':caps},ensure_ascii=False),encoding='utf-8')
        if health.get('exit_code')!=0 or not any(p.get('SessionId',0)>0 for p in health.get('daemon_processes',[])):raise ValueError('SSH已连接，但交互桌面服务尚未就绪；保持客户机桌面登录后检查原回执')
        if caps.get('exit_code')!=0 or caps.get('command_api_version')!=2:raise ValueError('命令执行组件协议核对失败')
        screen_reply=backend.remote.request(config,'cua',tool='get_screen_size',arguments={})
        try:screen=json.loads(screen_reply.get('stdout',''))
        except ValueError:raise ValueError('桌面服务返回无效屏幕状态') from None
        if screen_reply.get('exit_code')!=0 or not isinstance(screen,dict) or any(type(screen.get(k)) not in (int,float) or not 0<screen[k]<100000 for k in ('width','height')):raise ValueError('桌面服务尚不可读取屏幕；保持客户机桌面登录后检查原回执')
        # One harmless execution probe, tracked before dispatch; retries only query its ID.
        probe=stage/'command-probe.json'
        if not probe.exists():
            identifier=uuid.uuid4().hex;probe.write_text(json.dumps({'id':identifier}),encoding='utf-8')
            backend.remote.request(config,'command_start',arguments={'job_id':identifier,'script':"'ACMA-BRIDGE-OK'",'cwd':binding['guest_workspace'],'timeout_ms':10000,'output_limit':8192,'command_api_version':2,'env':{}})
        identifier=json.loads(probe.read_text())['id']
        deadline=time.monotonic()+20
        while True:
            command=backend.remote.request(config,'command_status',arguments={'job_id':identifier}).get('command',{})
            if command.get('state')=='succeeded' and command.get('exit_code')==0 and command.get('stdout','').strip()=='ACMA-BRIDGE-OK':break
            if command.get('state') in {'failed','stopped','timed_out','refused'} or time.monotonic()>deadline:raise ValueError('命令执行验证未通过，请检查原验证命令，不会重发')
            time.sleep(.5)
        if new_connection:
            # Publish trust only after authenticated execution and desktop checks pass.
            for name in ('known_hosts','ssh_config'):
                dest=directory/name
                with dest.open('x',encoding='utf-8') as out:out.write(Path(config[name]).read_text(encoding='utf-8'))
                config[name]=str(dest)
        temp=old.with_suffix('.new');temp.write_text(json.dumps(config,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(temp,old)
