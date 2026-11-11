const {contextBridge, ipcRenderer} = require('electron');
if (location.protocol === 'acma:' && location.hostname === 'desktop') contextBridge.exposeInMainWorld('acmaDesktop', Object.freeze({
  connect: () => ipcRenderer.invoke('desktop:connect'),
  startService: () => ipcRenderer.invoke('desktop:start'),
  chooseWorkspace: () => ipcRenderer.invoke('desktop:workspace')
}));
