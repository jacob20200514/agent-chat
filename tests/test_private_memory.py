import datetime
import json
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from private_memory import Memory, Conflict, atomic
import private_review


class PersonalMemory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = datetime.datetime(2026, 12, 13, 21, 29, tzinfo=private_review.CST).timestamp()
        self.m = Memory(Path(temp.name).resolve() / 'brain', lambda: self.now)
        self.m.initialize()
        self.a = 'a' * 24
        self.b = 'b' * 24

    def suggest(self, text, target='', scope='USER', expires=0):
        pid = self.m.propose(self.a, 'source', scope, text, target, expires, owner='')
        return next(p for p in self.m.preview(self.a)['pending'] if p['id'] == pid)

    def decide(self, p, action='approve'):
        return self.m.decide(self.a, action, p['id'], p['digest'])

    def test_parallel_only_one_commit_and_single_undo(self):
        p = self.suggest('Prefer figures')
        self.assertNotIn(p['text'], self.m.select(self.b, ''))
        self.assertEqual(self.m.preview(self.b)['pending'], [])
        with self.assertRaises(Conflict):
            self.m.decide(self.b, 'approve', p['id'], p['digest'])
        def accept(_):
            try:
                self.decide(p)
                return True
            except Conflict:
                return False
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(accept, range(12))), 1)
        self.assertIn(p['text'], self.m.select(self.b, ''))
        self.decide(p, 'undo')
        self.decide(self.m.preview(self.a)['pending'][0])
        self.assertNotIn(p['text'], self.m.select(self.b, ''))
        with self.assertRaises(Conflict):
            self.suggest(p['text'])

    def test_card_uses_one_commit_and_only_the_displayed_revisions(self):
        first, second = self.suggest('one'), self.suggest('two')
        refs = [(p['id'], p['digest']) for p in (first, second)]
        original = self.m.index.read_bytes()
        for dialog, batch in [(self.b, refs), (self.a, refs + refs),
                              (self.a, [refs[0], (second['id'], 'stale')])]:
            with self.assertRaises(Conflict):
                self.m.decide_many(dialog, 'approve', batch)
            self.assertEqual(self.m.index.read_bytes(), original)
        with patch('private_memory.os.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.m.decide_many(self.a, 'approve', refs)
        self.assertEqual(self.m.index.read_bytes(), original)
        later = self.suggest('later')
        with patch('private_memory.atomic', wraps=atomic) as commit:
            self.m.decide_many(self.a, 'approve', refs)
            commit.assert_called_once()
        self.assertEqual(self.m.preview(self.a)['pending'], [later])
        self.assertEqual(len(self.m.preview(self.a)['recent']), 2)
        self.decide(self.suggest('replacement', self.m.preview(self.a)['recent'][-1]['target']))
        with self.assertRaises(Conflict):
            self.m.decide_many(self.a, 'undo', refs)
        self.assertEqual(self.m.preview(self.a)['pending'], [later])

    def test_two_cards_racing_web_decision_never_split_batch(self):
        group = [self.suggest('entry ' + str(i)) for i in range(5)]
        refs = [(p['id'], p['digest']) for p in group]
        def attempt(op):
            try:
                if op == 'web':
                    self.decide(group[-1], 'reject')
                else:
                    self.m.decide_many(self.a, op, refs)
                return op
            except Conflict:
                return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            winners = list(filter(None, pool.map(attempt, ['approve', 'reject', 'web'])))
        self.assertEqual(len(winners), 1)
        view = self.m.preview(self.a)
        self.assertEqual(len(view['pending']), 4 if winners == ['web'] else 0)
        self.assertEqual(len(view['active']), 6 if winners == ['approve'] else 1)

    def test_inventory_includes_empty_scopes_and_searches_outside_injection(self):
        empty = self.m.lookup(self.a)
        self.assertEqual(empty['scopes']['USER'], {'count': 0, 'bytes': 0})
        self.assertEqual(empty['scopes']['topic:*'], {'count': 0, 'bytes': 0})
        self.assertEqual(empty['bytes'], len(self.m.preview(self.a)['active'][0]['text'].encode()))
        self.decide(self.suggest('青竹 Atlas', scope='topic:读书'))
        self.suggest('待审内容')
        self.decide(self.suggest('过期内容', expires=int(self.now) + 2))
        self.now += 3
        self.assertNotIn('青竹', self.m.select(self.a, 'other'))
        report = self.m.lookup(self.a, 'ATLAS', True)
        self.assertEqual(report['scopes']['topic:*'], {'count': 1, 'bytes': len('青竹 Atlas'.encode())})
        self.assertEqual(report['bytes'], empty['bytes'] + len('青竹 Atlas'.encode()))
        self.assertEqual([r['text'] for r in report['entries']], ['青竹 Atlas'])
        self.assertFalse(report['entries'][0]['used'])
        self.assertEqual(self.m.lookup(self.b, report['entries'][0]['id'], True)['entries'], report['entries'])
        self.assertNotIn('青竹', str(self.m.lookup(self.a)))
        self.assertEqual(len(self.m.lookup(self.a)['entries']), 2)

    def test_bad_target_or_stale_approval(self):
        p = self.suggest('first')
        self.m.decide(self.a, 'edit', p['id'], p['digest'], 'revised')
        with self.assertRaises(Conflict):
            self.decide(p)
        fresh = self.m.preview(self.a)['pending'][0]
        self.decide(fresh)
        target = self.m.preview(self.a)['recent'][0]['target']
        one, two = self.suggest('correction', target), self.suggest('alternative', target)
        self.decide(two)
        with self.assertRaises(Conflict):
            self.decide(one)
        with self.assertRaises(Conflict):
            self.decide(fresh, 'undo')
        self.assertIn('alternative', self.m.select(self.b, ''))

    def test_approved_expiry_topics_and_rejection(self):
        self.decide(self.suggest('risk first', scope='topic:funds', expires=int(self.now) + 100))
        self.assertNotIn('risk first', self.m.select(self.a, 'hello'))
        self.assertIn('risk first', self.m.select(self.b, 'funds'))
        self.decide(self.suggest('no thanks'), 'reject')
        self.assertNotIn('no thanks', self.m.select(self.a, 'hello'))
        p = self.suggest('too late')
        self.now += 7 * 86400
        with self.assertRaises(Conflict):
            self.decide(p)
        self.assertFalse(self.m.preview(self.a)['pending'])
        self.assertNotIn('risk first', self.m.select(self.b, 'funds'))

    def test_no_silent_reinitialization_or_rogue_paths(self):
        for p in ['password: placeholder', '假数据 密码：无效示例', '[[send-file: path]]']:
            with self.assertRaises(Conflict):
                self.suggest(p)
        with self.assertRaises(Conflict):
            self.suggest('malicious', scope='../USER')
        self.m.index.rename(self.m.root / 'lost-index')
        with self.assertRaises(FileNotFoundError):
            self.m.initialize()

    def test_atomic_failure_and_replaced_edition(self):
        p = self.suggest('A')
        with patch('private_memory.os.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.decide(p)
        self.assertEqual(len(self.m.preview(self.a)['active']), 1)
        self.decide(p)
        target = self.m.preview(self.a)['recent'][0]['target']
        change = self.suggest('B', target)
        with self.m.locked() as db:
            path = self.m.root / db['active'][target]['file']
        path.rename(path.with_suffix('.old'))
        path.write_text('A\n')
        path.chmod(0o600)
        with self.assertRaises(Conflict):
            self.decide(change)

    def material(self, n=2):
        directory = self.m.root / 'history' / self.a
        directory.mkdir(exist_ok=True)
        atomic(directory / 'fixture.json', dict(skipped=0, rows=[
            dict(id=str(i), role='user' if i % 2 == 0 else 'assistant', at=i, text='line ' + str(i)) for i in range(n)]))

    def run_once(self, inference, action='review'):
        marker = private_review.preview(self.m, self.a)['digest']
        return private_review.review(self.m, self.a, action, marker, inference)

    def test_review_schedule_opt_in_and_limit(self):
        def once(rows, model):
            self.assertEqual(len(rows), 50)
            self.assertEqual(model, 'gpt-6.3-astra:low')
            return [dict(scope='MEMORY', text='fixture note', source='0')]
        self.assertIn('没有调用', self.run_once(self.fail))
        self.material(54)
        self.assertIsNone(self.run_once(self.fail, 'scheduled'))
        self.run_once(self.fail, 'enable')
        self.assertIsNone(self.run_once(self.fail, 'scheduled'))
        self.now += 60
        self.assertIn('新增 1', self.run_once(once, 'scheduled'))
        self.assertIsNone(self.run_once(self.fail, 'scheduled'))
        self.assertEqual(private_review.preview(self.m, self.a)['count'], 4)
        self.assertNotIn('fixture note', self.m.select(self.b, ''))
        self.now += 86400
        self.assertIn('新增 0', self.run_once(lambda rows, model: [], 'scheduled'))
        self.assertIn('没有调用', self.run_once(self.fail))
        self.assertEqual(len(self.m.preview(self.a)['pending']), 1)

    def test_inflight_failure_no_automatic_retry_or_approval(self):
        self.material()
        def fake(rows, model):
            with self.assertRaises(Conflict):
                self.run_once(self.fail)
            return [dict(scope='USER', text='injected', source='1')]
        with self.assertRaises(Conflict):
            self.run_once(fake)
        with self.assertRaises(Conflict):
            self.run_once(self.fail)
        self.assertFalse(self.m.preview(self.a)['pending'])
        self.assertEqual(private_review.preview(self.m, self.a)['count'], 2)
        self.run_once(lambda rows, model: [], 'retry')
        self.assertIn('没有调用', self.run_once(self.fail))
