"""ACMA P1 local command entry; all task execution is in the pinned guest."""
import argparse
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.control import Store, Worker, GuestBackend, TERMINAL


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='operation', required=True)
    for name in ('worker', 'viewer', 'status', 'pause', 'resume', 'stop'):
        commands.add_parser(name)
    submit = commands.add_parser('submit')
    submit.add_argument('--file', required=True, type=Path)
    submit.add_argument('--task-id')
    get = commands.add_parser('get')
    get.add_argument('action_id')
    wait = commands.add_parser('wait')
    wait.add_argument('action_id')
    wait.add_argument('--timeout', type=float, default=45)
    resolve = commands.add_parser('resolve')
    resolve.add_argument('action_id')
    resolve.add_argument('--outcome', choices=('failed', 'succeeded', 'cancelled'), required=True)
    resolve.add_argument('--evidence', required=True)
    args = parser.parse_args()
    store = Store()
    if args.operation == 'viewer':
        from acma.viewer import main as viewer
        viewer()
        return 0
    if args.operation == 'worker':
        Worker(store, GuestBackend()).run()
        return 0
    if args.operation == 'resolve':
        store.resolve(args.action_id, args.outcome, args.evidence)
        result = store.get(args.action_id)
    elif args.operation in ('pause', 'resume', 'stop'):
        store.control({'pause': 'pause_requested', 'resume': 'resume_requested', 'stop': 'stop_requested'}[args.operation])
        result = {'mode': store.mode(), 'acknowledged': False}
    elif args.operation == 'submit':
        spec = json.loads(args.file.read_text(encoding='utf-8-sig'))
        result = {'action_id': store.submit(spec, args.task_id)}
    elif args.operation in ('get', 'wait'):
        deadline = time.monotonic() + (args.timeout if args.operation == 'wait' else 0)
        while True:
            result = store.get(args.action_id)
            if result['state'] in TERMINAL or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
    else:
        result = {'mode': store.mode(), 'actions': store.recent()}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        print(json.dumps({'error': str(error), 'automatic_retry': False}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
