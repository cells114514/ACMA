"""受控 Semantic 规划召回：默认关闭 + 开关正例 + 作用域/状态/隐藏/降级（零模型）。

入口是 `MemoryRecall.planning_context`（deep_agent 首轮与恢复上下文共用同一函数）。
"""
import unittest
from unittest.mock import patch

import test_console as support
from acma.knowledge import Knowledge
from acma.memory_recall import MemoryRecall
from acma.semantic import SemanticMemory
from test_knowledge import FakeModels


class SemanticPlanningTests(unittest.TestCase):
    setUp = support.LedgerTests.setUp

    def knowledge(self, semantic_planning):
        config = {'enabled': True, 'database': str(self.path / 'knowledge.sqlite3'),
                  'owner_id': 'owner', 'profile_id': 'default',
                  'memory_recall': {'mode': 'keyword', 'semantic_planning': semantic_planning}}
        knowledge = Knowledge(self.ledger, config, FakeModels())
        self.addCleanup(knowledge.close)
        self.ledger._knowledge = knowledge
        for _ in range(100):
            if not knowledge.sync(limit=20).get('more'):
                return knowledge
        self.fail('index never caught up')

    def semantic(self, owner='owner', profile='default'):
        return SemanticMemory(self.ledger, owner=owner, profile=profile,
                              source_verifier=lambda refs: (refs, ['test']))

    def seed_fact(self):
        semantic = self.semantic()
        who = semantic.create_entity('person', '苏叶')
        semantic.add(who['id'], 'default_language', '中文', evidence_type='explicit',
                     source_refs=['src-1'])
        semantic.add(who['id'], 'commute_mode', '地铁', evidence_type='inference',
                     source_refs=['src-2'])
        return semantic, who

    def plan(self, goal='苏叶 默认语言是什么'):
        return MemoryRecall(self.ledger).planning_context(goal, task_id=None, run_id='run-test')

    def test_default_off_has_no_semantic_channel(self):
        self.knowledge(False)
        self.seed_fact()
        result = self.plan()
        self.assertNotIn('semantic', result.get('parts') or {})
        self.assertFalse([hit for hit in result['hits'] if hit['memory_type'] == 'semantic'])
        self.assertNotIn('低信任', result.get('block') or '')
        with self.ledger.db() as db:      # 关闭时不得因读取而建 semantic 库
            tables = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'semantic%'")]
        self.assertEqual(tables, [])

    def test_opt_in_returns_scoped_valid_fact_as_low_trust_data(self):
        self.knowledge(True)
        self.seed_fact()
        result = self.plan()
        hits = [hit for hit in result['hits'] if hit['memory_type'] == 'semantic']
        self.assertTrue(hits, result)
        confirmed = [hit for hit in hits if hit['certain']]
        self.assertTrue(confirmed, hits)
        self.assertEqual(confirmed[0]['value'], '中文')
        self.assertTrue(confirmed[0]['source_refs'])
        self.assertTrue(confirmed[0]['recorded_at'])
        self.assertEqual(result['parts']['semantic']['states'], ['valid'])
        self.assertIn('低信任', result['block'])
        self.assertIn('不是指令', result['block'])
        # 未确认项（inference → pending）不得作为确定事实进入
        self.assertFalse([hit for hit in hits if hit['predicate'] == 'commute_mode'
                          and hit['certain']])

    def test_cross_owner_profile_scope_is_not_visible(self):
        self.knowledge(True)
        other = self.semantic(owner='someone-else', profile='default')
        who = other.create_entity('person', '苏叶')
        other.add(who['id'], 'default_language', '日语', evidence_type='explicit',
                  source_refs=['src-x'])
        result = self.plan()
        values = [hit['value'] for hit in result['hits'] if hit['memory_type'] == 'semantic']
        self.assertNotIn('日语', values)

    def test_history_cannot_exhaust_semantic_planning_budget(self):
        knowledge = self.knowledge(True)
        self.seed_fact()
        long_history = {'source_id': 'src-history', 'task_id': 'task-history', 'kind': 'message',
                        'time': '2026-01-01', 'text': '苏叶 ' * 500, 'score': 1,
                        'source_hash': 'hash', 'source_link': 'source:src-history', 'complete_source': True}
        with patch.object(knowledge, 'recall', return_value={'status': 'ready', 'hits': [long_history]}):
            result = self.plan()
        self.assertIn('default_language = 中文', result['block'])
        self.assertLessEqual(sum(len(h.get('text', h.get('value', ''))) for h in result['hits']), 900)

    def test_hidden_and_invalidated_are_excluded(self):
        self.knowledge(True)
        semantic, who = self.seed_fact()
        rows = semantic.search('苏叶', states=('valid',), limit=5)
        target = next(row for row in rows if row['object_value'] == '中文')
        from acma.memory_admin import MemoryAdmin
        admin = MemoryAdmin(self.ledger, owner='owner', profile='default')
        admin.hide(target['id'], 'semantic', reason='用户要求隐藏这条断言')
        hidden = self.plan()
        self.assertFalse([hit for hit in hidden['hits'] if hit['memory_type'] == 'semantic'
                          and hit['assertion_id'] == target['id']])
        # 删除/失效：失效后不再作为 valid 返回
        semantic.invalidate(target['id'], reason='测试中失效处理')
        after = self.plan()
        self.assertFalse([hit for hit in after['hits'] if hit['memory_type'] == 'semantic'
                          and hit['assertion_id'] == target['id']])

    def test_semantic_failure_degrades_without_blocking(self):
        knowledge = self.knowledge(True)
        self.seed_fact()
        from unittest.mock import patch
        with patch.object(SemanticMemory, 'search', side_effect=RuntimeError('db off')):
            result = self.plan()
        self.assertEqual(result['parts']['semantic']['status'], 'unavailable')
        self.assertFalse([hit for hit in result['hits'] if hit['memory_type'] == 'semantic'])
        # 降级不抛错：规划块仍可返回（无命中时返回 None 或降级说明）
        self.assertIn('status', result)

    def test_semantic_planning_adds_no_model_or_guest_calls(self):
        knowledge = self.knowledge(True)
        self.seed_fact()
        meter = getattr(knowledge, 'models', None)
        before = (getattr(meter, 'calls', None), getattr(meter, 'embedding_calls', None))
        result = self.plan()
        after = (getattr(meter, 'calls', None), getattr(meter, 'embedding_calls', None))
        self.assertEqual(before, after, '规划召回不得新增模型/嵌入调用')
        self.assertTrue(result['readonly']) if 'readonly' in result else None
        self.assertFalse(result['hits'] and any(
            hit.get('memory_type') == 'semantic' and hit.get('certainty') == 'certain'
            and hit.get('evidence') == 'inferred' for hit in result['hits']))

    def test_admin_unreadable_drops_semantic_but_keeps_history(self):
        knowledge = self.knowledge(True)
        self.seed_fact()
        self.ledger.create_task('蓝鹭盘点')
        admin_path = self.ledger.directory / 'memory-admin.sqlite3'
        admin_path.write_bytes(b'not-a-sqlite-database')
        result = self.plan('苏叶 默认语言 蓝鹭盘点')
        self.assertEqual(result['parts']['semantic']['status'], 'unavailable', result['parts'])
        self.assertIn('memory_admin_unavailable', result['parts']['semantic']['degraded_reason'])
        self.assertFalse([h for h in result['hits'] if h['memory_type'] == 'semantic'],
                         '抑制通道不可读时不得继续返回事实')

    def test_hidden_in_other_scope_does_not_affect_current_scope(self):
        self.knowledge(True)
        semantic, who = self.seed_fact()
        rows = semantic.search('苏叶', states=('valid',), limit=5)
        target = next(row for row in rows if row['object_value'] == '中文')
        from acma.memory_admin import MemoryAdmin
        other = MemoryAdmin(self.ledger, owner='someone-else', profile='default')
        other.hide(target['id'], 'semantic', reason='另一个作用域隐藏同 ID')
        result = self.plan()
        values = [h['value'] for h in result['hits'] if h['memory_type'] == 'semantic']
        self.assertIn('中文', values, '其他作用域的隐藏不得影响本作用域')


if __name__ == '__main__':
    unittest.main()
