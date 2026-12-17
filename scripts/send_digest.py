"""Send a 3-day ACMA activity digest through QQ SMTP (standalone).

Examples:
  python scripts/send_digest.py --dry-run
  python scripts/send_digest.py --recipient me@example.com
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.digest import DigestConfig, DigestState, parse_time, run_digest  # noqa: E402


def lock_file(path):
    handle = open(path, 'a+')
    try:
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except ImportError:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


def main():
    parser = argparse.ArgumentParser(description='ACMA 每 3 天活动摘要邮件')
    parser.add_argument('--ledger', type=Path,
                        default=ROOT / 'runtime/console/conversation.sqlite3')
    parser.add_argument('--state', type=Path,
                        default=ROOT / 'runtime/digest/digest.sqlite3')
    parser.add_argument('--recipient', default=os.environ.get('ACMA_DIGEST_TO', ''))
    parser.add_argument('--interval-days', type=int, default=3)
    parser.add_argument('--max-tasks', type=int, default=20)
    parser.add_argument('--max-attempts', type=int, default=3)
    parser.add_argument('--smtp-host', default=os.environ.get('ACMA_SMTP_HOST', 'smtp.qq.com'))
    parser.add_argument('--smtp-port', type=int, default=int(os.environ.get('ACMA_SMTP_PORT', '465')))
    parser.add_argument('--smtp-user', default=os.environ.get('ACMA_SMTP_USER', ''))
    parser.add_argument('--password-env', default='ACMA_SMTP_PASSWORD')
    parser.add_argument('--password-file', type=Path, help='从本机文件读取单行 SMTP 授权码')
    parser.add_argument('--starttls', action='store_true', help='使用 587 STARTTLS 而非 465 SSL')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--now', help='测试用 ISO 时间')
    parser.add_argument('--force', action='store_true', help='忽略 next_due，仅用于手动核对')
    parser.add_argument('--resolve-delivery', choices=('accepted', 'not-accepted'),
                        help='按独立 SMTP 证据结算原窗口，本次不发邮件')
    parser.add_argument('--window-start')
    parser.add_argument('--window-end')
    args = parser.parse_args()

    if args.resolve_delivery and (not args.recipient or args.dry_run or args.force
                                  or not all(parse_time(value) for value in (args.window_start, args.window_end))):
        parser.error('--resolve-delivery requires the original recipient and both window timestamps')
    if not (args.dry_run or args.resolve_delivery) and (not args.recipient or not args.smtp_user):
        print('缺少收件人或 SMTP 用户；请设置 ACMA_DIGEST_TO / ACMA_SMTP_USER，或先 --dry-run',
              file=sys.stderr)
        return 1
    password = os.environ.get(args.password_env, '')
    if args.password_file and not (args.dry_run or args.resolve_delivery):
        try:
            lines = args.password_file.read_text(encoding='utf-8-sig').strip().splitlines()
        except (OSError, UnicodeError):
            print('无法读取 SMTP 授权码文件', file=sys.stderr)
            return 1
        if len(lines) != 1 or not lines[0].strip():
            print('SMTP 授权码文件必须包含一行非空授权码', file=sys.stderr)
            return 1
        password = lines[0].strip()
    if not (args.dry_run or args.resolve_delivery) and not password:
        print('缺少 SMTP 授权码环境变量 ' + args.password_env, file=sys.stderr)
        return 1
    now = datetime.fromisoformat(args.now) if args.now else None
    state_path = Path(args.state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock = lock_file(str(state_path) + '.lock')
    try:
        if args.resolve_delivery:
            try:
                result = DigestState(state_path).resolve_delivery(
                    parse_time(args.window_start), parse_time(args.window_end),
                    hashlib.sha256(args.recipient.encode()).hexdigest(),
                    args.resolve_delivery == 'accepted', args.interval_days, args.max_attempts)
            except ValueError as error:
                parser.error(str(error))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        result = run_digest(DigestConfig(
            ledger=Path(args.ledger), state=state_path, recipient=args.recipient,
            smtp_host=args.smtp_host, smtp_port=args.smtp_port, smtp_user=args.smtp_user,
            smtp_password=password, use_ssl=not args.starttls,
            interval_days=args.interval_days, max_tasks=args.max_tasks,
            max_attempts=args.max_attempts, dry_run=args.dry_run), now=now, force=args.force)
    finally:
        lock.close()
    if args.dry_run and result.get('digest'):
        print(result['digest']['text'])
    printable = {key: value for key, value in result.items() if key != 'digest'}
    print(json.dumps(printable, ensure_ascii=False))
    return 0 if result['status'] in {'not_due', 'skipped_empty', 'sent', 'dry_run', 'duplicate'} else 3


if __name__ == '__main__':
    raise SystemExit(main())
