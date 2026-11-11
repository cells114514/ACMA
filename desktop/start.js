const status = document.querySelector('#status');
async function run(name) {
  const buttons = [...document.querySelectorAll('button')];
  buttons.forEach(b => b.disabled = true);
  try { const result = await window.acmaDesktop[name](); status.textContent = result.message; }
  catch { status.textContent = '连接失败，请重新连接或检查本地服务。'; }
  finally { buttons.forEach(b => b.disabled = false); }
}
document.querySelector('#retry').onclick = () => run('connect');
document.querySelector('#start').onclick = () => run('startService');
document.querySelector('#workspace').onclick = () => run('chooseWorkspace');
run('connect');
