const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const os=require('node:os');
const {localURL,externalURL,bounds,workspace}=require('../policy.cjs');
test('only exact controller origin may navigate inside the app',()=>{
  for(const value of ['http://127.0.0.1:8766/','http://127.0.0.1:8766/api/artifacts/a'])assert.equal(localURL(value),true);
  for(const value of ['http://localhost:8766','http://127.0.0.1:8767','https://127.0.0.1:8766','http://u:p@127.0.0.1:8766','file:///C:/x','javascript:alert(1)','http://127.0.0.1:8766.evil.com'])assert.equal(localURL(value),false);
});
test('external links cannot invoke commands or open local services',()=>{
  assert.equal(externalURL('https://example.org/help'),true);
  for(const value of ['file:///C:/Windows/a.exe','javascript:alert(1)','ms-settings:','http://localhost:8766','http://[::1]/','http://u:p@example.org'])assert.equal(externalURL(value),false);
});
test('window returns onscreen after disconnecting a monitor',()=>{
  const area={x:0,y:0,width:1280,height:720};
  assert.deepEqual(bounds({x:5000,y:-800,width:1400,height:1000},area),{x:0,y:0,width:1280,height:720});
  assert.deepEqual(bounds(null,area),{x:40,y:0,width:1200,height:720});
});
test('workspace requires service launcher, dedicated Python and built UI',()=>{
  const temp=fs.mkdtempSync(path.join(os.tmpdir(),'acma-desktop-test-'));
  try {
    assert.throws(()=>workspace(temp));
    for(const name of ['scripts/acma_desktop_service.pyw','runtime/deepagents/venv/Scripts/pythonw.exe','web/dist/index.html']){
      fs.mkdirSync(path.dirname(path.join(temp,name)),{recursive:true});fs.writeFileSync(path.join(temp,name),'');
    }
    assert.equal(workspace(temp),temp);
  }finally{fs.rmSync(temp,{recursive:true,force:true});}
});
