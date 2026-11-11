"""Run the same model-prepared session used by the interactive controller."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.control import Store
from acma.p3_session import PlannedSession
from acma.p2_deepseek_model import DeepSeekChatModel


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('goal');p.add_argument('--thinking',action='store_true');args=p.parse_args()
    model=DeepSeekChatModel(thinking='enabled' if args.thinking else 'disabled',max_tokens=4096)
    def emit(e):
        if e['kind'] in {'task_contract','assistant_message','agent_feedback','session_finished','preparation_refused','plan_updated','task_summary'}:print(json.dumps(e,ensure_ascii=True)[:1800],flush=True)
    session=PlannedSession(Store(),model,emit);session.send(args.goal);result=session.run()
    print('REPORT',session.path);print(json.dumps(result,ensure_ascii=True))
    return 0 if result.get('verified') else 1


if __name__=='__main__':raise SystemExit(main())
