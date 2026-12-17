"""Run one QQ pull cycle against the pinned guest through the controller queue.

Usage: python scripts/qq_pull_once.py [--ack-generation N]
No model calls or desktop input. Guest writes are limited to outbox acknowledgements.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.control import Store, VM_ID  # noqa: E402
from acma.conversation import ConversationStore  # noqa: E402
from acma.event_runtime import EventRuntime  # noqa: E402
from acma import qq_pull  # noqa: E402


def run_script(store: Store, workspace: str, script: str, timeout_ms: int = 30000) -> str:
    spec = {'kind': 'command', 'vm_id': VM_ID, 'script': script, 'cwd': workspace,
            'timeout_ms': timeout_ms, 'output_limit': 65536}
    action = store.submit(spec)
    deadline = time.monotonic() + timeout_ms / 1000 + 45
    while time.monotonic() < deadline:
        record = store.get(action)
        if record['state'] in {'succeeded', 'failed', 'unknown', 'refused', 'cancelled', 'timed_out'}:
            result = record.get('result') or {}
            if record['state'] != 'succeeded':
                raise RuntimeError(f'guest command {record["state"]}: ' + str(result.get('error') or result.get('stderr'))[:400])
            if result.get('output_truncated') or result.get('stdout_truncated'):
                raise RuntimeError('guest outbox response truncated; no acknowledgement written')
            return result.get('stdout') or ''
        time.sleep(0.3)
    raise RuntimeError('guest command did not settle; no retry')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ack-generation', type=int)
    parser.add_argument('--print-state', action='store_true')
    args = parser.parse_args()
    from acma.vm_binding import current
    workspace = current()['guest_workspace']
    store = Store()
    runtime = EventRuntime(ConversationStore())
    if args.ack_generation is not None:
        print(json.dumps(runtime.qq.ack(args.ack_generation), ensure_ascii=False))
        return 0
    if args.print_state:
        print(json.dumps(runtime.qq.state(), ensure_ascii=False))
        return 0
    result = qq_pull.QqPull(runtime, lambda script: run_script(store, workspace, script)).once()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
