"""Explicit local setup. Downloads pinned model DATA, not upstream scripts."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import urllib.request
import venv

ROOT=Path(__file__).resolve().parents[1]
MODELS={
 'embedding':('intfloat/multilingual-e5-small','614241f622f53c4eeff9890bdc4f31cfecc418b3','MIT'),
 'reranker':('cross-encoder/mmarco-mMiniLMv2-L12-H384-v1','1427fd652930e4ba29e8149678df786c240d8825','Apache-2.0'),
}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('D:/ACMA-memory'))
    parser.add_argument('--write-config',action='store_true')
    args=parser.parse_args();base=args.root.resolve();base.mkdir(parents=True,exist_ok=True)
    environment=base/'venv';python=environment/'Scripts/python.exe'
    if not python.exists():venv.EnvBuilder(with_pip=True).create(environment)
    subprocess.run([str(python),'-m','pip','install','--disable-pip-version-check','-r',str(ROOT/'requirements-memory.lock.txt')],check=True,
                   creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    manifest={}
    for role,(repo,revision,license_name) in MODELS.items():
        directory=base/'models'/role;directory.mkdir(parents=True,exist_ok=True);files={}
        for name in ('tokenizer.json','tokenizer_config.json','config.json','README.md','onnx/model.onnx'):
            target=directory/Path(name).name
            if not target.exists():
                request=urllib.request.Request(f'https://huggingface.co/{repo}/resolve/{revision}/{name}',headers={'User-Agent':'ACMA-memory-setup'})
                partial=target.with_suffix(target.suffix+'.partial')
                with urllib.request.urlopen(request,timeout=60) as response,partial.open('wb') as output:
                    while block:=response.read(1024*1024):output.write(block)
                partial.replace(target)
            digest=hashlib.sha256()
            with target.open('rb') as stream:
                while block:=stream.read(1024*1024):digest.update(block)
            files[target.name]={'sha256':digest.hexdigest(),'bytes':target.stat().st_size}
        manifest[role]={'repo':repo,'revision':revision,'license':license_name,'files':files}
    (base/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    if args.write_config:
        target=ROOT/'configs/knowledge.local.json'
        if target.exists():raise SystemExit('Local config already exists; retained it. Models and manifest are ready.')
        value=json.loads((ROOT/'configs/knowledge.example.json').read_text(encoding='utf-8'))
        value.update(python=str(python),embedding_dir=str(base/'models/embedding'),reranker_dir=str(base/'models/reranker'),database=str(base/'knowledge.sqlite3'))
        target.write_text(json.dumps(value,indent=2),encoding='utf-8')
    print('Pinned local models ready. Retrieval stays disabled until explicitly enabled in local config.')


if __name__=='__main__':main()
