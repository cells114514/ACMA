"""Open the packaged ACMA desktop window without launching a command prompt."""
import ctypes
from pathlib import Path
import subprocess

root = Path(__file__).resolve().parents[1]
exe = root / 'runtime/desktop/ACMA-win32-x64/ACMA.exe'
if exe.is_file():
    subprocess.Popen([str(exe)], cwd=str(root), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
else:
    ctypes.windll.user32.MessageBoxW(None, 'Desktop package is missing. Build desktop/package.json first.', 'ACMA', 0x10)
