"""P2 task entry. Existing P1 worker required; never resumes P1 implicitly."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2 import Engine, QueueDispatcher, TaskStore, NeedsReview
from acma.p2_model import ReplayModel, JsonEndpointModel
from acma.p2_local_model import LocalChatModel
from acma.p2_metrics import collect, export


def main():
    if hasattr(sys.stdout,'reconfigure'): sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='operation',required=True)
    create=sub.add_parser('create'); create.add_argument('--file',required=True,type=Path)
    show=sub.add_parser('show'); show.add_argument('task_id')
    timings=sub.add_parser('timings');timings.add_argument('task_id');timings.add_argument('--output',type=Path)
    reconcile=sub.add_parser('reconcile');reconcile.add_argument('task_id');reconcile.add_argument('--evidence',required=True)
    run=sub.add_parser('run'); run.add_argument('task_id')
    source=run.add_mutually_exclusive_group(required=True)
    source.add_argument('--replay',type=Path); source.add_argument('--endpoint')
    source.add_argument('--local-chat-endpoint')
    run.add_argument('--model',default='acma-qwen-local')
    args=parser.parse_args(); tasks=TaskStore()
    if args.operation=='create':
        print(json.dumps({'task_id':tasks.create(json.loads(args.file.read_text(encoding='utf-8-sig')))})); return 0
    if args.operation=='show':
        print(json.dumps(tasks.get(args.task_id),ensure_ascii=False,indent=2)); return 0
    if args.operation=='reconcile':
        from acma.control import Store
        record=tasks.reconcile(args.task_id,args.evidence,Store())
        print(json.dumps({'task_id':record['id'],'state':record['state'],'automatic_resume':False}));return 0
    if args.operation=='timings':
        record=tasks.get(args.task_id)
        destination=args.output or tasks.directory/'timings'/args.task_id
        from acma.control import Store
        summary=export([{'name':'task','task_id':record['id'],'state':record['state'],
                         'metrics':collect(record,Store())}],destination)
        print(json.dumps({'directory':str(destination),'summary':summary},ensure_ascii=False,indent=2));return 0
    if args.replay:
        model=ReplayModel(json.loads(args.replay.read_text(encoding='utf-8-sig'))); model_source='offline_replay'
    elif args.local_chat_endpoint:
        model=LocalChatModel(args.local_chat_endpoint,args.model); model_source='local_llama_cpp'
    else:
        model=JsonEndpointModel(args.endpoint); model_source='json_endpoint'
    record=Engine(tasks,QueueDispatcher(),model).run(args.task_id)
    print(json.dumps({'task_id':record['id'],'state':record['state'],'detail':record.get('detail'),
                      'actions':record['actions'],'model_calls':record['model_calls'],
                      'decision_source':model_source},ensure_ascii=False))
    return 0 if record['state']=='verified' else 2


if __name__=='__main__':
    try: raise SystemExit(main())
    except (ValueError,KeyError,RuntimeError,OSError,NeedsReview) as error:
        print(json.dumps({'error':str(error),'automatic_retry':False}),file=sys.stderr)
        raise SystemExit(1)
