"""Double-click the modern console; no visible command window, no task replay."""
from pathlib import Path
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser

root=Path(__file__).resolve().parents[1]
url='http://127.0.0.1:8766'
logs=root/'runtime/console';logs.mkdir(parents=True,exist_ok=True)
if sys.stdout is None:sys.stdout=open(logs/'server.stdout.txt','a',encoding='utf-8')
if sys.stderr is None:sys.stderr=open(logs/'server.stderr.txt','a',encoding='utf-8')

if '--serve' in sys.argv:
    os.environ['LANGSMITH_TRACING']='false'
    os.environ['LANGCHAIN_TRACING_V2']='false'
    sys.path.insert(0,str(root/'src'))
    import uvicorn
    from acma.console_service import create_app
    uvicorn.run(create_app(),host='127.0.0.1',port=8766,log_config=None)
else:
    def ready():
        try:
            with urllib.request.urlopen(url+'/api/state',timeout=1) as response:
                return 'conversation_id' in response.read(262144).decode('utf-8')
        except Exception:return False
    if not ready():
        python=root/'runtime/deepagents/venv/Scripts/pythonw.exe'
        if not python.is_file():raise RuntimeError('请先按docs/p3/console.md安装独立环境')
        subprocess.Popen([str(python),str(Path(__file__).resolve()),'--serve'],cwd=str(root),
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        for _ in range(40):
            if ready():break
            time.sleep(.25)
    if ready():webbrowser.open(url)
    else:raise RuntimeError('控制台启动失败；查看runtime/console/server.stderr.txt')
