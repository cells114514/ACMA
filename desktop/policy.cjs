const fs = require('node:fs');
const path = require('node:path');
const ORIGIN = 'http://127.0.0.1:8766';
const START = 'acma://desktop/';
function localURL(value) {
  try { const u = new URL(value); return u.origin === ORIGIN && !u.username && !u.password; }
  catch { return false; }
}
function externalURL(value) {
  try { const u = new URL(value); return ['https:', 'http:'].includes(u.protocol) && !u.username && !u.password && !['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname); }
  catch { return false; }
}
function workspace(root) {
  const p = path.resolve(root);
  for (const file of ['scripts/acma_desktop_service.pyw', 'runtime/deepagents/venv/Scripts/pythonw.exe', 'web/dist/index.html']) {
    if (!fs.existsSync(path.join(p, file))) throw Error('找不到完整的 ACMA 工作区，请在应用菜单中选择现有 ACMA 文件夹。');
  }
  return p;
}
function bounds(saved, display) {
  const w = Math.min(display.width, Math.max(760, Number(saved?.width) || 1200));
  const h = Math.min(display.height, Math.max(560, Number(saved?.height) || 800));
  const x = Number(saved?.x), y = Number(saved?.y);
  return {width: Math.round(w), height: Math.round(h),
    x: Number.isFinite(x) ? Math.round(Math.min(display.x + display.width - w, Math.max(display.x, x))) : Math.round(display.x + (display.width - w) / 2),
    y: Number.isFinite(y) ? Math.round(Math.min(display.y + display.height - h, Math.max(display.y, y))) : Math.round(display.y + (display.height - h) / 2)};
}
module.exports = {ORIGIN, START, localURL, externalURL, workspace, bounds};
