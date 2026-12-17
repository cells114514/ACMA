"""Periodic task digest email (standalone; reads the ledger read-only).

No ACMA runtime imports and no schema changes to the ledger. State and dedupe
live in a sidecar SQLite database so the scheduled job can run without reloading
the console service.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import smtplib
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

TERMINAL_STATES = {'answered', 'verified', 'error', 'needs_review', 'cancelled'}
STATE_LABELS = {'answered': '已完成', 'verified': '已核验', 'error': '失败',
                'needs_review': '需关注', 'cancelled': '已取消'}
SECRET_PATTERNS = (
    re.compile(r'\bsk-[A-Za-z0-9_-]{8,}'),
    re.compile(r'\bBearer\s+[A-Za-z0-9._-]{8,}', re.I),
    re.compile(r'\b(?:password|passwd|token|cookie|api[_-]?key)\s*[:=]\s*\S+', re.I),
    re.compile(r'[A-Za-z]:\\[^\s，。；;]+'),
)


def now_utc():
    return datetime.now(timezone.utc)


def parse_time(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip().replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def redact(text, limit=500):
    value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(text or '')).strip()
    for pattern in SECRET_PATTERNS:
        value = pattern.sub('[redacted]', value)
    return value[:limit]


def _result_summary(result):
    if not isinstance(result, dict):
        return ''
    return redact(result.get('summary') or result.get('error') or '')


class DigestState:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS state(
                id INTEGER PRIMARY KEY CHECK(id=1), next_due TEXT, last_status TEXT,
                last_error TEXT, updated TEXT, window_start TEXT, window_end TEXT);
                CREATE TABLE IF NOT EXISTS runs(
                window_start TEXT NOT NULL, window_end TEXT NOT NULL, recipient_hash TEXT NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
                created TEXT NOT NULL, sent_at TEXT, PRIMARY KEY(window_start,window_end,recipient_hash));''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(state)')}
            for name in ('window_start', 'window_end'):
                if name not in columns:
                    db.execute('ALTER TABLE state ADD COLUMN ' + name + ' TEXT')

    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return _Context(db)

    def state(self):
        with self.db() as db:
            row = db.execute('SELECT * FROM state WHERE id=1').fetchone()
        return dict(row) if row else {}

    def next_due(self):
        return parse_time(self.state().get('next_due'))

    def advance(self, next_due, status, error=None, window_start=None, window_end=None):
        with self.db() as db:
            self._advance(db, next_due, status, error, window_start, window_end)

    @staticmethod
    def _advance(db, next_due, status, error=None, window_start=None, window_end=None):
        db.execute('INSERT INTO state(id,next_due,last_status,last_error,updated,window_start,window_end) '
                       'VALUES(1,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET next_due=excluded.next_due,'
                       'last_status=excluded.last_status,last_error=excluded.last_error,'
                       'updated=excluded.updated,window_start=excluded.window_start,window_end=excluded.window_end',
                       (next_due.isoformat(), status, error, now_utc().isoformat(),
                        window_start.isoformat() if window_start else None,
                        window_end.isoformat() if window_end else None))

    def run(self, window_start, window_end, recipient_hash):
        with self.db() as db:
            row = db.execute('SELECT * FROM runs WHERE window_start=? AND window_end=? AND recipient_hash=?',
                             (window_start.isoformat(), window_end.isoformat(), recipient_hash)).fetchone()
        return dict(row) if row else None

    def record_start(self, window_start, window_end, recipient_hash, attempts):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._unconfirmed(db):
                return False
            db.execute('INSERT INTO runs(window_start,window_end,recipient_hash,status,attempts,created) '
                       'VALUES(?,?,?,?,?,?) ON CONFLICT(window_start,window_end,recipient_hash) '
                       'DO UPDATE SET status=excluded.status,attempts=excluded.attempts WHERE runs.status != ?',
                       (window_start.isoformat(), window_end.isoformat(), recipient_hash,
                        'sending', attempts, now_utc().isoformat(), 'sent'))
            return db.execute('SELECT changes()').fetchone()[0] == 1

    @staticmethod
    def _unconfirmed(db):
        return db.execute("SELECT status,window_start,window_end,attempts FROM runs "
                          "WHERE status IN ('sending','delivery_unknown') ORDER BY created LIMIT 1").fetchone()

    def unconfirmed(self):
        with self.db() as db:
            row = self._unconfirmed(db)
            return dict(row) if row else None

    def resolve_delivery(self, window_start, window_end, recipient_hash, accepted, interval_days, max_attempts):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            key = (window_start.isoformat(), window_end.isoformat(), recipient_hash)
            row = db.execute('SELECT status,attempts FROM runs WHERE window_start=? AND window_end=? '
                             'AND recipient_hash=?', key).fetchone()
            if not row or row['status'] not in {'sending', 'delivery_unknown'}:
                raise ValueError('No unresolved delivery matches this window and recipient')
            status = 'sent' if accepted else 'failed'
            db.execute('UPDATE runs SET status=?,error=?,sent_at=? WHERE window_start=? AND window_end=? '
                       'AND recipient_hash=?', (status, None if accepted else 'operator_confirmed_not_accepted',
                                               now_utc().isoformat() if accepted else None, *key))
            if not accepted and row['attempts'] < max_attempts:
                self._advance(db, window_start, 'retry', window_start=window_start, window_end=window_end)
            else:
                self._advance(db, window_end + timedelta(days=interval_days), 'sent' if accepted else 'failed_skipped')
            return {'status': status, 'attempts': row['attempts']}

    def record(self, window_start, window_end, recipient_hash, status, attempts, error=None, *,
               advance=None):
        with self.db() as db:
            db.execute('INSERT INTO runs(window_start,window_end,recipient_hash,status,attempts,error,created,sent_at) '
                       'VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(window_start,window_end,recipient_hash) '
                       'DO UPDATE SET status=excluded.status,attempts=excluded.attempts,'
                       'error=excluded.error,sent_at=excluded.sent_at',
                       (window_start.isoformat(), window_end.isoformat(), recipient_hash, status,
                        attempts, error, now_utc().isoformat(),
                        now_utc().isoformat() if status == 'sent' else None))
            if advance:
                self._advance(db, *advance)


class _Context:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.db.rollback()
        else:
            self.db.commit()
        self.db.close()


@dataclass
class DigestConfig:
    ledger: Path
    state: Path
    recipient: str
    smtp_host: str = 'smtp.qq.com'
    smtp_port: int = 465
    smtp_user: str = ''
    smtp_password: str = ''
    use_ssl: bool = True
    interval_days: int = 3
    max_tasks: int = 20
    max_attempts: int = 3
    dry_run: bool = False


def _ro(path):
    uri = 'file:' + Path(path).as_posix() + '?mode=ro'
    if not Path(str(path) + '-wal').exists():
        uri += '&immutable=1'
    db = sqlite3.connect(uri, uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def load_tasks(ledger, window_start, window_end):
    if not Path(ledger).is_file():
        raise FileNotFoundError(str(ledger))
    db = _ro(ledger)
    try:
        rows = db.execute('SELECT id,goal,state,created,finished,result FROM tasks '
                          'WHERE finished IS NOT NULL AND legacy_session IS NULL AND state IN (%s)'
                          % ','.join('?' for _ in TERMINAL_STATES),
                          tuple(TERMINAL_STATES)).fetchall()
        events = {}
        for row in rows:
            events[row['id']] = db.execute(
                "SELECT data FROM events WHERE task_id=? AND kind='task_summary' ORDER BY seq DESC LIMIT 1",
                (row['id'],)).fetchone()
    finally:
        db.close()
    tasks = []
    for row in rows:
        finished = parse_time(row['finished'])
        if finished is None or not (window_start <= finished < window_end):
            continue
        try:
            result = json.loads(row['result'] or '{}')
        except (TypeError, ValueError):
            result = {}
        summary = _result_summary(result)
        if not summary and events.get(row['id']):
            try:
                summary = redact(json.loads(events[row['id']]['data']).get('value') or '')
            except (TypeError, ValueError):
                summary = ''
        tasks.append({'id': row['id'], 'goal': redact(row['goal'], 300), 'state': row['state'],
                      'finished': finished.isoformat(), 'summary': summary or redact(row['goal'], 300)})
    tasks.sort(key=lambda item: item['finished'])
    return tasks


def build_digest(tasks, window_start, window_end, max_tasks=20):
    counts = {}
    for task in tasks:
        counts[task['state']] = counts.get(task['state'], 0) + 1
    shown = tasks[-max_tasks:] if len(tasks) > max_tasks else tasks
    lines = ['ACMA 最近 %d 天摘要（%s 至 %s）' % (
        max(1, round((window_end - window_start).total_seconds() / 86400)),
        window_start.astimezone().strftime('%Y-%m-%d %H:%M'),
        window_end.astimezone().strftime('%Y-%m-%d %H:%M')), '']
    if counts:
        lines.append('完成 %d · 失败 %d · 待关注 %d · 取消 %d' % (
            counts.get('answered', 0) + counts.get('verified', 0), counts.get('error', 0),
            counts.get('needs_review', 0), counts.get('cancelled', 0)))
        lines.append('')
    for task in shown:
        stamp = parse_time(task['finished']).astimezone().strftime('%m-%d %H:%M')
        lines.append('- %s [%s] %s' % (stamp, STATE_LABELS.get(task['state'], task['state']),
                                       task['summary'] or task['goal']))
    if len(tasks) > len(shown):
        lines.append('……另有 %d 条未显示，请在控制台查看' % (len(tasks) - len(shown)))
    text = '\n'.join(lines).strip() + '\n'
    html_rows = ''.join('<li>%s <b>%s</b> %s</li>' % (
        html.escape(parse_time(task['finished']).astimezone().strftime('%m-%d %H:%M')),
        html.escape(STATE_LABELS.get(task['state'], task['state'])),
        html.escape(task['summary'] or task['goal'])) for task in shown)
    html_body = '<html><body><h2>ACMA 最近摘要</h2><p>%s 至 %s</p><ul>%s</ul></body></html>' % (
        html.escape(window_start.astimezone().strftime('%Y-%m-%d %H:%M')),
        html.escape(window_end.astimezone().strftime('%Y-%m-%d %H:%M')), html_rows)
    return {'text': text, 'html': html_body, 'counts': counts, 'tasks': tasks,
            'window_start': window_start, 'window_end': window_end}


class DeliveryNotAccepted(Exception):
    """The transport can establish that the server did not accept this message."""


def smtp_send(config, subject, text, html_body):
    message = EmailMessage()
    message['From'] = config.smtp_user
    message['To'] = config.recipient
    message['Subject'] = subject
    message.set_content(text)
    message.add_alternative(html_body, subtype='html')
    client = None
    try:
        try:
            if config.use_ssl:
                client = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=20)
            else:
                client = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=20)
                client.starttls()
            client.login(config.smtp_user, config.smtp_password)
        except (OSError, smtplib.SMTPException) as error:
            raise DeliveryNotAccepted(type(error).__name__) from error
        try:
            client.send_message(message)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as error:
            raise DeliveryNotAccepted(type(error).__name__) from error
    finally:
        if client is not None:
            try:
                client.close()
            except OSError:
                pass


def run_digest(config, now=None, sender=None, force=False):
    now = now or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    state = DigestState(config.state)
    unconfirmed = state.unconfirmed()
    if unconfirmed and not config.dry_run:
        return {**unconfirmed, 'status': 'delivery_unknown'}
    snapshot = state.state()
    next_due = state.next_due()
    pending_start = parse_time(snapshot.get('window_start'))
    pending_end = parse_time(snapshot.get('window_end'))
    if pending_start and pending_end and snapshot.get('last_status') == 'retry':
        window_start, window_end = pending_start, pending_end
    elif next_due is None:
        window_start, window_end = now - timedelta(days=config.interval_days), now
    else:
        if now < next_due and not force:
            return {'status': 'not_due', 'next_due': next_due.isoformat()}
        window_start = next_due - timedelta(days=config.interval_days)
        window_end = max(now, next_due)
    tasks = load_tasks(config.ledger, window_start, window_end)
    digest = build_digest(tasks, window_start, window_end, max_tasks=config.max_tasks)
    if config.dry_run:
        return {'status': 'dry_run', 'digest': digest, 'attempts': 0}
    recipient_hash = hashlib.sha256(config.recipient.encode()).hexdigest()
    previous = state.run(window_start, window_end, recipient_hash)
    if previous and previous['status'] == 'sent':
        next_due = window_end + timedelta(days=config.interval_days)
        state.advance(next_due, 'sent')
        return {'status': 'duplicate', 'next_due': next_due.isoformat()}
    if not tasks:
        next_due = window_end + timedelta(days=config.interval_days)
        state.record(window_start, window_end, recipient_hash, 'skipped_empty', 0)
        state.advance(next_due, 'skipped_empty')
        return {'status': 'skipped_empty', 'next_due': next_due.isoformat(), 'digest': digest}
    attempts = (previous['attempts'] if previous else 0) + 1
    if not state.record_start(window_start, window_end, recipient_hash, attempts):
        uncertain = state.unconfirmed()
        return {**uncertain, 'status': 'delivery_unknown'} if uncertain else {'status': 'duplicate'}
    subject = 'ACMA 最近 %d 天摘要' % config.interval_days
    try:
        (sender or smtp_send)(config, subject, digest['text'], digest['html'])
    except DeliveryNotAccepted as error:
        message = redact(str(error), 160)
        if attempts >= config.max_attempts:
            next_due = window_end + timedelta(days=config.interval_days)
            state.record(window_start, window_end, recipient_hash, 'failed', attempts, message,
                         advance=(next_due, 'failed_skipped', message))
            return {'status': 'failed_skipped', 'error': message, 'next_due': next_due.isoformat()}
        state.record(window_start, window_end, recipient_hash, 'failed', attempts, message,
                     advance=(window_start, 'retry', message, window_start, window_end))
        return {'status': 'retry', 'error': message, 'attempts': attempts}
    except Exception as error:
        message = type(error).__name__
        state.record(window_start, window_end, recipient_hash, 'delivery_unknown', attempts, message)
        return {'status': 'delivery_unknown', 'error': message, 'attempts': attempts,
                'window_start': window_start.isoformat(), 'window_end': window_end.isoformat()}
    next_due = window_end + timedelta(days=config.interval_days)
    state.record(window_start, window_end, recipient_hash, 'sent', attempts, advance=(next_due, 'sent'))
    return {'status': 'sent', 'digest': digest, 'next_due': next_due.isoformat()}
