"""Print user-run P2 acceptance prompts or collect local evidence; never runs guest tasks."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_acceptance import PROMPTS,collect_suite
from acma.control import ROOT,Store


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('operation',choices=['prompts','status','report','gate'])
    parser.add_argument('--case',choices=list(PROMPTS));args=parser.parse_args()
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    if args.operation=='prompts':
        for case,prompt in PROMPTS.items():
            if not args.case or case==args.case:print(prompt+'\n')
        return 0
    report=collect_suite(ROOT/'runtime/p2');store=Store()
    with store.db() as db:pending=db.execute("SELECT count(*) FROM actions WHERE state IN ('queued','running','unknown')").fetchone()[0]
    report['controller']={'mode':store.mode(),'pending':pending}
    report['complete']=bool(report['complete'] and store.mode()=='paused' and pending==0 and not report['read_errors'])
    if args.operation=='report':
        directory=ROOT/'runtime/p2/acceptance-report';directory.mkdir(parents=True,exist_ok=True)
        (directory/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        lines=['# P2 固定用例验收报告','','状态：'+('全部通过' if report['complete'] else '未完成，禁止标记P2验收通过'),'','| 用例 | 结果 | 状态 |','|---|---|---|']
        lines += ['| '+c['case_id']+' | '+('通过' if c['passed'] else '未通过')+' | '+c['state']+' |' for c in report['cases']]
        (directory/'report.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if args.operation!='gate' or report['complete'] else 1


if __name__=='__main__':raise SystemExit(main())
