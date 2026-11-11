"""User-launched upgrade of the fixed guest command bridge and idle console."""
import ctypes
import os
from pathlib import Path
import subprocess
import json
from datetime import datetime,timezone

root=Path(__file__).resolve().parents[1]
receipt=root/'runtime/command-upgrade-launch.json'
receipt.parent.mkdir(parents=True,exist_ok=True)
launch={'time':datetime.now(timezone.utc).isoformat(),'entry':str(Path(__file__).resolve()),'requested_upgrade':True}
receipt.write_text(json.dumps(launch,ensure_ascii=False),encoding='utf-8')
ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
arguments=subprocess.list2cmdline(['-NoProfile','-NonInteractive','-ExecutionPolicy','RemoteSigned',
    '-File',str(root/'scripts/start_console_admin.ps1'),'-UpgradeCommands'])
result=ctypes.windll.shell32.ShellExecuteW(None,'runas',str(ps),arguments,str(root),0)
launch['launch_result']=result
receipt.write_text(json.dumps(launch,ensure_ascii=False),encoding='utf-8')
if result<=32:ctypes.windll.user32.MessageBoxW(None,'Upgrade was cancelled or failed. No task command was sent.','ACMA',0x10)
