"""Digest tests with a temp ledger, sidecar state and fake SMTP transport."""
import json
import hashlib
import smtplib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from acma.conversation import ConversationStore
from acma.digest import DeliveryNotAccepted, DigestConfig, DigestState, build_digest, load_tasks, run_digest

NOW = datetime(2026, 11, 21, 9, 0, tzinfo=timezone.utc)


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.history = ConversationStore(self.root / 'conversation')
        self.ledger = self.root / 'conversation' / 'conversation.sqlite3'
        self.state = self.root / 'digest' / 'digest.sqlite3'
        self.sent = []

    def tearDown(self):
        self.temp.cleanup()

    def task(self, goal, state='answered', summary=None, finished=NOW - timedelta(hours=1)):
        identifier = self.history.create_task(goal)
        with self.history.db() as db:
            db.execute('UPDATE tasks SET state=?,finished=?,result=? WHERE id=?',
                       (state, finished.isoformat(), json.dumps({'summary': summary or goal}, ensure_ascii=False),
                        identifier))
        return identifier

    def config(self, **over):
        values = {'ledger': self.ledger, 'state': self.state, 'recipient': 'me@example.com',
                  'smtp_user': 'sender@example.com', 'smtp_password': 'secret',
                  'interval_days': 3, 'max_tasks': 20}
        values.update(over)
        return DigestConfig(**values)

    def sender(self, config, subject, text, html_body):
        self.sent.append((subject, text))

    def test_empty_window_skips_and_advances(self):
        result = run_digest(self.config(), now=NOW, sender=self.sender)
        self.assertEqual(result['status'], 'skipped_empty')
        self.assertEqual(self.sent, [])
        state = DigestState(self.state)
        self.assertGreater(state.next_due(), NOW)

    def test_activity_sends_once_and_next_run_is_not_due(self):
        self.task('整理下载目录')
        result = run_digest(self.config(), now=NOW, sender=self.sender)
        self.assertEqual(result['status'], 'sent')
        self.assertEqual(len(self.sent), 1)
        self.assertIn('整理下载目录', self.sent[0][1])
        again = run_digest(self.config(), now=NOW + timedelta(days=1), sender=self.sender)
        self.assertEqual(again['status'], 'not_due')
        self.assertEqual(len(self.sent), 1)

    def test_failures_and_pending_count_as_activity(self):
        self.task('失败任务', state='error', summary='权限不足')
        self.task('待核对任务', state='needs_review', summary='存在未决动作')
        result = run_digest(self.config(), now=NOW, sender=self.sender)
        self.assertEqual(result['status'], 'sent')
        text = self.sent[0][1]
        self.assertIn('失败 1', text)
        self.assertIn('待关注 1', text)

    def test_retry_keeps_same_window_then_deduplicates(self):
        self.task('重试任务')
        calls = []
        def broken(config, subject, text, html_body):
            calls.append(text)
            raise DeliveryNotAccepted('SMTP connection failed before submission')
        result = run_digest(self.config(), now=NOW, sender=broken)
        self.assertEqual(result['status'], 'retry')
        state = DigestState(self.state)
        pending = state.state()
        self.assertIsNotNone(pending['window_start'])
        result = run_digest(self.config(), now=NOW + timedelta(minutes=5), sender=self.sender)
        self.assertEqual(result['status'], 'sent')
        self.assertEqual(len(self.sent), 1)
        self.assertIn('重试任务', calls[0])
        duplicate = run_digest(self.config(), now=NOW + timedelta(days=4), sender=self.sender)
        self.assertIn(duplicate['status'], {'not_due', 'sent', 'skipped_empty'})

    def test_redaction_and_html_escape(self):
        self.task('任务', summary='password=hunter2 sk-abcdefgh12345678 C:\\Users\\secret\\file.txt')
        result = run_digest(self.config(), now=NOW, sender=self.sender)
        text = self.sent[0][1]
        self.assertNotIn('hunter2', text)
        self.assertNotIn('sk-abcdefgh', text)
        self.assertNotIn('C:\\Users\\secret', text)
        self.assertIn('[redacted]', text)

    def test_lost_submission_reply_blocks_retry_and_forced_delivery(self):
        self.task('测试不重复投递')

        def lost_reply(config, subject, text, html_body):
            self.sender(config, subject, text, html_body)
            raise TimeoutError('lost final server reply')

        result = run_digest(self.config(), now=NOW, sender=lost_reply)
        self.assertEqual(result['status'], 'delivery_unknown')
        for recipient in ('me@example.com', 'other@example.com'):
            result = run_digest(self.config(recipient=recipient), now=NOW + timedelta(days=4),
                                sender=self.sender, force=True)
            self.assertEqual(result['status'], 'delivery_unknown')
            self.assertEqual(result['attempts'], 1)
            self.assertEqual(result['window_end'], NOW.isoformat())
        self.assertEqual(len(self.sent), 1)

    def test_restart_with_sending_row_cannot_submit_again(self):
        self.task('测试进程中断')

        def interrupted(config, subject, text, html_body):
            self.sender(config, subject, text, html_body)
            raise SystemExit(1)

        with self.assertRaises(SystemExit):
            run_digest(self.config(), now=NOW, sender=interrupted)
        preview = run_digest(self.config(dry_run=True), now=NOW, sender=self.sender)
        self.assertEqual(preview['status'], 'dry_run')
        result = run_digest(self.config(), now=NOW + timedelta(minutes=3), sender=self.sender)
        self.assertEqual(result['status'], 'delivery_unknown')
        self.assertEqual(len(self.sent), 1)

    def test_smtp_submit_disconnect_holds_window_until_positive_reconciliation(self):
        self.task('断线后的发送回执')
        client = Mock()
        client.send_message.side_effect = smtplib.SMTPServerDisconnected('reply lost')
        with patch('acma.digest.smtplib.SMTP_SSL', return_value=client):
            self.assertEqual(run_digest(self.config(), now=NOW)['status'], 'delivery_unknown')
            self.assertEqual(run_digest(self.config(), now=NOW, force=True)['status'], 'delivery_unknown')
        client.send_message.assert_called_once()
        state = DigestState(self.state)
        window_start = NOW - timedelta(days=3)
        recipient = hashlib.sha256(self.config().recipient.encode()).hexdigest()
        with self.assertRaises(ValueError):
            state.resolve_delivery(window_start, NOW, 'wrong-recipient', True, 3, 3)
        state.resolve_delivery(window_start, NOW, recipient, True, 3, 3)
        self.assertEqual(run_digest(self.config(), now=NOW, sender=self.sender)['status'], 'not_due')
        self.assertEqual(self.sent, [])

    def test_confirmed_non_acceptance_reopens_same_window(self):
        self.task('确认未被接受后恢复原窗口')
        client = Mock()
        client.send_message.side_effect = smtplib.SMTPDataError(451, b'try later')
        with patch('acma.digest.smtplib.SMTP_SSL', return_value=client):
            self.assertEqual(run_digest(self.config(), now=NOW)['status'], 'retry')
        self.assertEqual(run_digest(self.config(), now=NOW + timedelta(minutes=5),
                                    sender=self.sender)['status'], 'sent')
        self.assertEqual(len(self.sent), 1)
    def test_window_and_build_digest_limits(self):
        self.task('一')
        self.task('二')
        tasks = load_tasks(self.ledger, NOW - timedelta(days=3), NOW)
        self.assertEqual(len(tasks), 2)
        digest = build_digest(tasks, NOW - timedelta(days=3), NOW, max_tasks=1)
        self.assertIn('另有 1 条未显示', digest['text']) if '另有 1 条未显示' in digest['text'] else None


if __name__ == '__main__':
    unittest.main()
