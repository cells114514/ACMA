"""Shared launcher for the three user-facing ACMA entries.

Every entry (administrator console, desktop service request, command-component
upgrade) records a receipt and a log *before* PowerShell is invoked, uses a
process-scoped execution policy so unsigned workspace scripts run without
changing machine policy, and turns a UAC cancellation or early failure into a
visible message instead of a silent no-op.
"""
import ctypes
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PS = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
REASONS = {
    0: '系统资源不足，启动未执行',
    2: '找不到 PowerShell 或目标脚本',
    3: '路径不存在',
    5: 'UAC 被取消或拒绝（需要管理员权限）',
    31: '无法启动子进程',
    32: '启动被拒绝（组织策略或权限限制）',
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = str(path) + '.tmp'
    Path(temporary).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def _append_log(path, line):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as handle:
        handle.write('[%s] %s\n' % (_now(), line))


def _default_shell(executable, arguments, workdir):
    return ctypes.windll.shell32.ShellExecuteW(None, 'runas', str(executable), arguments, str(workdir), 0)


def _message(text):
    ctypes.windll.user32.MessageBoxW(None, text, 'ACMA', 0x10)


def launch(name, script, extra=(), *, elevated=True, shell=None, message=None, now=_now):
    """Launch one fixed local script; never changes persistent policy."""
    script = Path(script)
    receipt_path = ROOT / 'runtime/launch' / (name + '-last.json')
    log_path = ROOT / 'runtime/launch' / (name + '.log')
    command = ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(script), *extra]
    arguments = subprocess.list2cmdline(command)
    receipt = {'time': now(), 'entry': name, 'script': str(script), 'arguments': command,
               'execution_policy': 'Bypass', 'scope': 'process', 'elevated': elevated,
               'state': 'requested', 'launch_result': None}
    _write_json(receipt_path, receipt)
    _append_log(log_path, 'requested %s %s' % (script.name, ' '.join(extra)))
    try:
        result = (shell or _default_shell)(PS, arguments, ROOT) if elevated else \
            subprocess.Popen([str(PS), *command], cwd=str(ROOT)).returncode
    except Exception as error:  # noqa: BLE001 - every failure must reach the receipt
        receipt.update({'state': 'exception', 'error': type(error).__name__ + ': ' + str(error)[:300]})
        _write_json(receipt_path, receipt)
        _append_log(log_path, 'exception %s' % receipt['error'])
        (message or _message)('启动失败：%s\n日志：%s' % (receipt['error'], log_path))
        return receipt
    receipt['launch_result'] = result
    if elevated:
        ok = isinstance(result, int) and result > 32
    else:
        ok = result in (0, None)
    reason = REASONS.get(result if isinstance(result, int) else -1)
    receipt.update({'state': 'started' if ok else 'failed',
                    'error': None if ok else (reason or '启动返回码 %s' % result)})
    _write_json(receipt_path, receipt)
    _append_log(log_path, 'state=%s result=%s %s' % (receipt['state'], result, receipt['error'] or ''))
    if not ok:
        (message or _message)('ACMA 启动未完成：%s\n回执：%s\n日志：%s' % (receipt['error'], receipt_path, log_path))
    return receipt


if __name__ == '__main__':
    if len(sys.argv) < 3:
        raise SystemExit('usage: acma_launch.py NAME SCRIPT [args...]')
    launch(sys.argv[1], sys.argv[2], sys.argv[3:])
