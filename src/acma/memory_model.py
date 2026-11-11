"""Offline model subprocess; console environment has no ML dependencies."""
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import uuid


class LocalModels:
    def __init__(self,config):
        self.config=config;self.process=None;self.lock=threading.Lock();self.replies=queue.Queue()
        self.fingerprint=config['model_revision']

    def close(self):
        process=self.process;self.process=None
        if process:
            if process.poll() is None:process.terminate()
            try:process.wait(timeout=3)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=3)
            for stream in (process.stdin,process.stdout):
                if stream:stream.close()

    def _start(self):
        if self.process and self.process.poll() is None:return
        self.close();self.replies=queue.Queue()
        env={**os.environ,'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','DO_NOT_TRACK':'1','PYTHONIOENCODING':'utf-8'}
        self.process=subprocess.Popen([self.config['python'],str(Path(__file__).with_name('memory_worker.py')),
            self.config['embedding_dir'],self.config['reranker_dir']],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,text=True,encoding='utf-8',bufsize=1,env=env,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        stream=self.process.stdout;replies=self.replies
        def read():
            try:
                for line in stream:
                    try:replies.put(json.loads(line))
                    except ValueError:replies.put({'error':'invalid model reply'})
            except (OSError,ValueError):pass
            finally:replies.put({'error':'model worker ended'})
        threading.Thread(target=read,daemon=True,name='acma-memory-replies').start()

    def request(self,operation,**arguments):
        with self.lock:
            self._start();identifier=uuid.uuid4().hex
            try:
                self.process.stdin.write(json.dumps({'id':identifier,'operation':operation,**arguments},ensure_ascii=False)+'\n');self.process.stdin.flush()
                result=self.replies.get(timeout=self.config.get('model_timeout',45))
                if result.get('id')!=identifier or result.get('error'):raise RuntimeError(result.get('error','model reply identity mismatch'))
                return result['result']
            except (OSError,queue.Empty,RuntimeError) as error:
                self.close()
                raise RuntimeError('Local retrieval model unavailable; no remote fallback') from error

    def embed(self,texts,query=False):return self.request('embed',texts=texts,query=query)
    def rerank(self,query,texts):return self.request('rerank',query=query,texts=texts)
