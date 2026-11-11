"""User-launched UAC entry for fixed Hyper-V tools; no visible command window."""
import ctypes
import os
from pathlib import Path
import subprocess

root=Path(__file__).resolve().parents[1]
ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
arguments=subprocess.list2cmdline(['-NoProfile','-NonInteractive','-ExecutionPolicy','RemoteSigned',
                                  '-File',str(root/'scripts/start_console_admin.ps1')])
result=ctypes.windll.shell32.ShellExecuteW(None,'runas',str(ps),arguments,str(root),0)
if result<=32:
    ctypes.windll.user32.MessageBoxW(None,'Administrator launch was cancelled or failed. No VM action was sent.','ACMA',0x10)
