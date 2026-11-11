"""Only a user's desktop-app click requests the existing admin service launcher."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
ps = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
arguments = subprocess.list2cmdline(['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
    '-File', str(root / 'scripts/start_console_admin.ps1'), '-NoBrowser'])
result = ctypes.windll.shell32.ShellExecuteW(None, 'runas', str(ps), arguments, str(root), 0)
sys.exit(0 if result > 32 else 1)
