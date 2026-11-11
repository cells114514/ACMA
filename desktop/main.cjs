const {app, BrowserWindow, Menu, dialog, ipcMain, protocol, net, shell, screen, session} = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const {spawn} = require('node:child_process');
const {ORIGIN, START, localURL, externalURL, workspace, bounds} = require('./policy.cjs');
protocol.registerSchemesAsPrivileged([{scheme:'acma', privileges:{standard:true, secure:true, supportFetchAPI:true}}]);
app.setName('ACMA');
app.setAppUserModelId('ACMA.Desktop');
const smoke = process.argv.includes('--smoke-test');
const startupOnly = smoke && process.argv.includes('--smoke-startup-only');
if (smoke) {
  const isolated=path.join(app.getPath('temp'), 'acma-desktop-smoke');
  fs.mkdirSync(isolated,{recursive:true});app.setPath('userData',isolated);
}
const settingsFile = path.join(app.getPath('userData'), 'window.json');
function read(file) { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return {}; } }
let settings = read(settingsFile), win, connecting = null, serviceLaunching = false, closing = false;
let root = settings.workspace || (app.isPackaged ? read(path.join(process.resourcesPath, 'workspace.json')).root : path.resolve(__dirname, '..'));
function save() {
  fs.mkdirSync(path.dirname(settingsFile), {recursive:true});
  const temporary = settingsFile + '.new';
  fs.writeFileSync(temporary, JSON.stringify({...settings, workspace:root}));
  fs.renameSync(temporary, settingsFile);
}
async function probe() {
  try {
    const res = await net.fetch(ORIGIN + '/api/state', {signal:AbortSignal.timeout(4000)});
    const value = await res.json();
    return res.ok && typeof value.conversation_id === 'string' && value.runtime_engine === 'deepagents-event-driven-v1' ? value : null;
  } catch { return null; }
}
async function connect() {
  if (startupOnly) return {message:'启动页隔离测试：未连接服务，未请求管理员权限。'};
  if (connecting) return connecting;
  connecting = (async () => {
    const state = await probe();
    if (!state) return {message:'Agent 服务尚未连接。可启动服务，或稍后重新连接。'};
    if (win && !win.isDestroyed() && !localURL(win.webContents.getURL())) await win.loadURL(ORIGIN);
    return {message:'已连接 Agent 服务。'};
  })().finally(() => connecting = null);
  return connecting;
}
async function chooseWorkspace() {
  const selected = await dialog.showOpenDialog(win, {title:'选择现有 ACMA 工作区', properties:['openDirectory']});
  if (selected.canceled) return {message:'已取消选择。'};
  try { root = workspace(selected.filePaths[0]); save(); return {message:'工作区已设置，可启动服务。'}; }
  catch (error) { return {message:error.message}; }
}
async function startService() {
  if (smoke) return {message:'测试模式不启动服务。'};
  if (serviceLaunching) return {message:'启动确认仍在进行，请勿重复启动。'};
  serviceLaunching = true;
  try {
    // An online service is reused, never restarted by the desktop wrapper.
    if (await probe()) return connect();
    root = workspace(root || '');
    const child = spawn(path.join(root, 'runtime/deepagents/venv/Scripts/pythonw.exe'),
      [path.join(root, 'scripts/acma_desktop_service.pyw')], {cwd:root, windowsHide:true, stdio:'ignore'});
    await new Promise((resolve,reject) => {child.once('error',reject); child.once('exit',code => code===0?resolve():reject(Error('管理员启动已取消或失败；没有派发虚拟机操作。')));});
    for (let i=0; i<60; i++) {
      if (await probe()) return connect();
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    return {message:'尚未连接服务。请查看启动提示；不会自动重复请求管理员权限。'};
  } catch (error) { return {message:error.message}; }
  finally { serviceLaunching = false; }
}
function show() { if(win) {if(win.isMinimized())win.restore();win.show();win.focus();} }
function guardSender(event) {
  if (!win || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame || event.senderFrame.url !== START) throw Error('此入口仅用于应用启动页。');
}
async function createWindow() {
  const restored = bounds(settings.bounds, screen.getPrimaryDisplay().workArea);
  win = new BrowserWindow({...restored, minWidth:760, minHeight:560, title:'ACMA', icon:path.join(__dirname,'icon.png'), backgroundColor:'#0c121c', show:!smoke,
    webPreferences:{preload:path.join(__dirname, 'preload.cjs'), nodeIntegration:false, contextIsolation:true, sandbox:true, webSecurity:true, backgroundThrottling:false, offscreen:smoke, partition:'persist:acma'}});
  win.webContents.session.setPermissionRequestHandler((_wc,_permission,callback) => callback(false));
  win.webContents.session.setPermissionCheckHandler(() => false);
  win.webContents.session.webRequest.onHeadersReceived((details, callback) => {
    const headers={...details.responseHeaders};
    if(localURL(details.url))headers['Content-Security-Policy']=["default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; frame-src 'none'; base-uri 'self'; form-action 'self'"];
    callback({responseHeaders:headers});
  });
  win.webContents.setWindowOpenHandler(({url}) => {
    if (externalURL(url)) void shell.openExternal(url);
    else if (localURL(url)) {
      // Read-only screenshot/history links remain in a separate isolated viewer.
      const u = new URL(url);
      if (/^\/api\/(artifacts|uploads|knowledge\/source)\//.test(u.pathname)) {
        const viewer = new BrowserWindow({parent:win,width:1000,height:740,webPreferences:{nodeIntegration:false,contextIsolation:true,sandbox:true,partition:'persist:acma'}});
        viewer.webContents.setWindowOpenHandler(() => ({action:'deny'}));
        viewer.webContents.on('will-navigate',(event,target) => {if(!localURL(target))event.preventDefault();});
        void viewer.loadURL(url);
      }
    }
    return {action:'deny'};
  });
  win.webContents.on('will-navigate',(event,url) => {
    if (!localURL(url) && url!==START) {event.preventDefault();if(externalURL(url))void shell.openExternal(url);}
  });
  win.webContents.on('will-redirect',(event,url) => {if(!localURL(url)&&url!==START)event.preventDefault();});
  win.webContents.on('will-attach-webview',event => event.preventDefault());
  win.webContents.on('did-fail-load',(_event,code,_text,url,isMain) => {
    if(smoke)console.log('SMOKE_LOAD_FAILED',code,url,isMain);
    if(isMain && code!==-3 && localURL(url)) void win.loadURL(START);
  });
  win.on('close', event => {
    if (smoke || closing) return;
    event.preventDefault();
    if (win._checkingClose) return;
    win._checkingClose = true;
    void (async()=>{
      try {
        const state=await probe();
        if(state?.active_task || !state) {
          const answer=await dialog.showMessageBox(win,{type:'question',title:state?'任务仍在运行':'无法确认任务状态',message:state?'关闭窗口后，任务仍会在后台继续。':'当前服务不可达，关闭窗口不会停止可能仍在运行的后台任务。',detail:'若要暂停或结束任务，请返回对话界面操作。',buttons:['返回任务','关闭窗口'],defaultId:0,cancelId:0});
          if(answer.response!==1)return;
        }
        settings.bounds=win.getNormalBounds();save();closing=true;win.close();
      } finally {if(win&&!win.isDestroyed())win._checkingClose=false;}
    })();
  });
  await win.loadURL(START);
}
if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on('second-instance',show);
  app.whenReady().then(async()=>{
    session.fromPartition('persist:acma').protocol.handle('acma', request => {
      const url=new URL(request.url), files={'/':'start.html','/start.css':'start.css','/start.js':'start.js'};
      const name=url.hostname==='desktop'&&files[url.pathname];
      const types={'start.html':'text/html; charset=utf-8','start.js':'text/javascript; charset=utf-8','start.css':'text/css; charset=utf-8'};
      return name?new Response(fs.readFileSync(path.join(__dirname,name)),{headers:{'Content-Type':types[name]}}):new Response('Not found',{status:404});
    });
    for (const [name,handler] of Object.entries({connect,start:startService,workspace:chooseWorkspace}))
      ipcMain.handle('desktop:'+name,async event => {guardSender(event);return handler();});
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      {label:'应用',submenu:[{label:'重新连接',click:()=>void connect()},{label:'启动 Agent 服务',click:()=>void startService()},
        {label:'选择 ACMA 工作区',click:()=>void chooseWorkspace()},{type:'separator'},{role:'quit',label:'退出窗口'}]},
      {label:'编辑',submenu:[{role:'undo',label:'撤销'},{role:'redo',label:'重做'},{type:'separator'},{role:'cut',label:'剪切'},{role:'copy',label:'复制'},{role:'paste',label:'粘贴'},{role:'selectAll',label:'全选'}]},
      {label:'视图',submenu:[{role:'reload',label:'刷新界面'},{role:'resetZoom',label:'实际大小'},{role:'zoomIn',label:'放大'},{role:'zoomOut',label:'缩小'},{role:'togglefullscreen',label:'全屏'}]}
    ]));
    await createWindow();
    if(smoke) {
      try {
        console.log('SMOKE_WINDOW_LOADED');
        const result=await connect();
        await new Promise(resolve=>setTimeout(resolve,3500));
        const details=await win.webContents.executeJavaScript(`({title:document.title,body:document.body.innerText.slice(0,4000),node:typeof require,bridge:typeof window.acmaDesktop})`);
        const output=path.join(root,'runtime/desktop-smoke');fs.mkdirSync(output,{recursive:true});
        const suffix=startupOnly?'startup':'live';
        fs.writeFileSync(path.join(output,suffix+'.json'),JSON.stringify({result,url:win.webContents.getURL(),details,sandbox:win.webContents.getLastWebPreferences().sandbox},null,2));
        console.log('SMOKE_DOM_READ');
        const shot=await Promise.race([win.webContents.capturePage(),new Promise((_resolve,reject)=>setTimeout(()=>reject(Error('Screenshot timeout')),8000))]);fs.writeFileSync(path.join(output,suffix+'.png'),shot.toPNG());
        app.exit((startupOnly?win.webContents.getURL()===START&&details.bridge==='object':localURL(win.webContents.getURL())&&details.bridge==='undefined')&&details.node==='undefined'?0:1);
      } catch(error) {console.error(error);app.exit(1);}
    }
  }).catch(error=>{dialog.showErrorBox('ACMA',error.message);app.exit(1);});
}
app.on('window-all-closed',()=>app.quit());
