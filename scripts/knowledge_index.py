"""Local engineering CLI: reads retained history, never controls the VM."""
import argparse
import json
from pathlib import Path
import sys

if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from acma.knowledge import Knowledge,ReadOnlyHistory


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,default=ROOT/'configs/knowledge.local.json')
    parser.add_argument('--source',type=Path,default=ROOT/'runtime/console')
    parser.add_argument('--build',action='store_true')
    parser.add_argument('--query')
    parser.add_argument('--mode',choices=['dense','keyword','hybrid'],default='dense')
    args=parser.parse_args();config=json.loads(args.config.read_text(encoding='utf-8'))
    knowledge=Knowledge(ReadOnlyHistory(args.source),config)
    try:
        if args.build:
            if not knowledge.enabled:raise SystemExit('Knowledge is disabled in local config')
            while knowledge.sync(limit=8).get('more'):pass
        result=knowledge.recall(args.query,mode=args.mode) if args.query else knowledge.status()
        print(json.dumps(result,ensure_ascii=False,indent=2))
    finally:knowledge.close()


if __name__=='__main__':main()
