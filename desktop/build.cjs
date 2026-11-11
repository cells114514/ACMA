const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
async function main(){
  const {packager}=await import('@electron/packager');
  const root=path.resolve(__dirname,'..');
  const zipDir=path.join(root,'runtime/electron-download');
  const version=require('./package.json').devDependencies.electron;
  const zipName=`electron-v${version}-win32-x64.zip`, zipPath=path.join(zipDir,zipName);
  if(fs.existsSync(zipPath)){
    const expected=require('./node_modules/electron/checksums.json')[zipName];
    const actual=crypto.createHash('sha256').update(fs.readFileSync(zipPath)).digest('hex');
    if(!expected||actual!==expected)throw Error('Electron ZIP checksum mismatch; package was not built.');
  }
  const paths=await packager({dir:__dirname,out:path.join(root,'runtime/desktop'),name:'ACMA',platform:'win32',arch:'x64',
    icon:path.join(__dirname,'icon.ico'),...(fs.existsSync(zipPath)?{electronZipDir:zipDir}:{}),
    asar:true,overwrite:true,prune:true,ignore:[/^\/tests(?:\/|$)/,/^\/build\.cjs$/],
    win32metadata:{CompanyName:'ACMA',FileDescription:'ACMA Desktop Console',ProductName:'ACMA'}});
  for(const directory of paths){
    fs.writeFileSync(path.join(directory,'resources/workspace.json'),JSON.stringify({root}));
    console.log(path.join(directory,'ACMA.exe'));
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
