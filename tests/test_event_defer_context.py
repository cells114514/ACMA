"""2A-2b：事件不丢失（defer）、Context 结束原因、GUI Epoch 闸门。"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.console_service import Console  # noqa: E402
from acma.conversation import ConversationStore  # noqa: E402
from acma.control import Store, Worker  # noqa: E402
from acma.task_context import ContextRegistry  # noqa: E402


class DeferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.history = ConversationStore(base / 'console')
        self.console = Console(self.history, Store(base / 'queue'))

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, event_id):
        with self.history.db() as db:
            return db.execute('SELECT state FROM event_inbox WHERE id=?', (event_id,)).fetchone()[0]

    def test_busy_task_event_is_deferred_not_ignored(self):
        task = self.console.submit('目标 A')
        event = self.console.runtime.claim(self.console.dispatch_owner)
        self.console.runtime.defer(event['id'], 'task_busy')
        self.assertEqual(self.state(event['id']), 'deferred')
        self.assertIsNone(self.console.runtime.claim(self.console.dispatch_owner))

    def test_deferred_event_returns_when_task_releases(self):
        task = self.console.submit('目标 A')
        event = self.console.runtime.claim(self.console.dispatch_owner)
        self.console.runtime.defer(event['id'], 'task_busy')
        released = self.console.runtime.release_deferred(task)
        self.assertEqual(released, 1)
        self.assertEqual(self.state(event['id']), 'received')
        claimed = self.console.runtime.claim(self.console.dispatch_owner)
        self.assertEqual(claimed['id'], event['id'])

    def test_different_task_deferred_events_are_untouched(self):
        a = self.console.submit('目标 A')
        b = self.console.submit('目标 B')
        event_a = self.console.runtime.claim(self.console.dispatch_owner)
        self.console.runtime.defer(event_a['id'], 'task_busy')
        with self.history.db() as db:
            received = [row[1] for row in db.execute("SELECT id,task_id FROM event_inbox WHERE state='received'")]
        self.assertIn(b, received)
        self.console.runtime.release_deferred(a)
        with self.history.db() as db:
            states = {row[0]: row[1] for row in db.execute('SELECT task_id,state FROM event_inbox')}
        self.assertEqual(states[a], 'received')
        self.assertEqual(states[b], 'received')
        self.assertNotIn(a, [task for task, state in states.items() if state == 'deferred'])


class ContextFinishTests(unittest.TestCase):
    def test_four_end_reasons_are_recorded(self):
        registry = ContextRegistry()
        for reason in ('completed', 'budget_exhausted', 'cancelled', 'error'):
            context = registry.for_task('task-' + reason, 'run-1')
            registry.finish('task-' + reason, reason)
            self.assertEqual(context.finished_reason, reason)
            self.assertIsNotNone(context.finished_at)

    def test_context_survives_finish_for_later_reading(self):
        registry = ContextRegistry()
        context = registry.for_task('task-a', 'run-1')
        context.emit('最后一条输出')
        registry.finish('task-a', 'completed')
        self.assertIs(registry.get('task-a'), context)
        self.assertEqual(registry.get('task-a').drain(), ['最后一条输出'])

    def test_unknown_reason_rejected(self):
        registry = ContextRegistry()
        registry.for_task('task-a')
        with self.assertRaises(ValueError):
            registry.finish('task-a', 'whatever')


class EpochGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.worker = Worker(self.store, object(), host_control=True)

    def tearDown(self):
        self.tmp.cleanup()

    def spec(self, **extra):
        base = {'vm_id': 'x', 'kind': 'desktop', 'tool': 'click',
                'capture': 'action-1', 'arguments': {'pid': 1, 'window_id': 2, 'x': 3, 'y': 4}}
        base.update(extra)
        return base

    def test_matching_epoch_passes(self):
        self.worker.bump_gui_epoch()
        epoch = self.worker.gui_epoch()
        self.assertIsNone(self.worker.gui_epoch_gate(self.spec(observe_epoch=epoch)))

    def test_stale_epoch_requires_reobserve(self):
        self.worker.bump_gui_epoch()
        stale = self.worker.gui_epoch()
        self.worker.bump_gui_epoch()
        result = self.worker.gui_epoch_gate(self.spec(observe_epoch=stale))
        self.assertIsNotNone(result)
        self.assertTrue(result['reobserve_required'])
        self.assertFalse(result['dispatched'])
        self.assertEqual(result['gui_epoch'], stale + 1)

    def test_missing_epoch_refused_only_when_required(self):
        self.assertIsNone(self.worker.gui_epoch_gate(self.spec()))
        with self.store.db() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('require_gui_epoch','1')")
        result = self.worker.gui_epoch_gate(self.spec())
        self.assertTrue(result['reobserve_required'])
        self.assertEqual(result['reason'], 'missing_observe_epoch')

    def test_non_desktop_actions_are_not_gated(self):
        self.assertIsNone(self.worker.gui_epoch_gate({'kind': 'observe', 'tool': 'get_window_state'}))


if __name__ == '__main__':
    unittest.main()
