"""Synthetic, isolated archives; never consult the user's Pi sessions."""
import datetime
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from private_memory import Conflict, Memory, atomic
from private_history import History

A, B = 'a'*24, 'b'*24
NATIVE = '11111111-1234-5678-9999-000000000001'


def archive(m, dialog, *texts):
    folder = m.root / 'history' / dialog
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / (NATIVE + '.json')
    at = datetime.datetime(2026, 12, 12, 15, 59, 59, tzinfo=datetime.timezone.utc)
    rows = [dict(id=NATIVE+':m'+str(i), at=(at+datetime.timedelta(seconds=i)).isoformat(),
                 role='assistant' if i % 2 else 'user', text=s) for i, s in enumerate(texts)]
    atomic(path, dict(skipped=1, rows=rows))
    return path


class Search(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = Memory(Path(tmp.name).resolve() / 'brain')
        self.m.initialize()
        self.h = History(self.m)
        self.addCleanup(self.h.close)

    def query(self, q, **kw):
        # These fixtures exercise explicit cross-dialog search.
        kw.setdefault('scope','all')
        return self.h.query(dict(query=q, **kw), A)

    def test_identity_branch_and_coverage(self):
        self.assertEqual('empty', self.query('青')['coverage']['state'])
        p = archive(self.m, A, '青竹', '按月汇总', '青竹 ＰＩ++')
        archive(self.m, B, '青竹')
        group = self.query('青竹')
        self.assertEqual(3, len(group['items']))
        self.assertEqual(3, len({r['ref'] for r in group['items']}))
        self.assertEqual(2, len(self.query('2026-12-12')['items']))
        self.assertEqual(1, len(self.query('2026-12-13', author='user')['items']))
        self.assertEqual(1, len(self.query('青竹', scope='here', author='user', query_date='2026-12-12')['items']))
        self.assertFalse(self.query('竹青')['items'])
        with self.assertRaises(Conflict):
            self.query('2026-13')
        row = self.query('青 pi++')['items'][0]
        self.assertEqual('青竹 ＰＩ++', row['text'])
        detail = dict(ref=row['ref'], revision=row['revision'])
        self.assertEqual(2, len(self.h.query(detail, A)['items']))
        archive(self.m, A, '青竹', '不同分支', '已更正')
        with self.assertRaises(Conflict):
            self.h.query(detail, A)
        self.assertFalse(self.query('pi++')['items'])
        p.write_text('{')
        self.assertEqual('partial', self.query('青')['coverage']['state'])
        self.assertEqual(1, len(self.query('青')['items']))
        self.assertEqual('unavailable', self.query('青', scope='here')['coverage']['state'])
        archive(self.m, A, '恢复正常')
        self.assertEqual('ok', self.query('恢复')['coverage']['state'])
        p.unlink()
        self.assertFalse(self.query('恢复')['items'])

    def test_exact_and_cursor(self):
        rng = random.Random(47)
        alphabet = '笺转财青a 三名月帐"ßπ日ｐ＊２－%_! OR银行公司电话甲咖啡𝄞🍏é+\u0301\u3000'
        texts = ['青竹_% ' + ''.join(rng.choices(alphabet, k=42)) for _ in range(52)] + ['_ß́ ｐa']
        archive(self.m, A, *texts)
        def fold(x):
            return unicodedata.normalize('NFKC', x).casefold()
        for q in ['_ß́ ｐa', '青', '青竹', '＊', '青竹_%', 'ß', '青 甲', '"OR"', '名', '＋', 'Ａ 甲']:
            expected = [s for s in reversed(texts) if all(t in fold(s) for t in fold(q).split())]
            hits, page = [], self.query(q)
            while True:
                hits.extend(i['text'] for i in page['items'])
                if not page.get('next'):
                    break
                page = self.query(q, cursor=page['next'])
            self.assertEqual(expected, hits)
        page = self.query('青')
        archive(self.m, A, '青')
        with self.assertRaises(Conflict):
            self.query('青', cursor=page['next'])

    def test_hybrid_filter_fallback_and_retraction(self):
        from private_vectors import Vectors
        archive(self.m, A, '去航站楼搭地铁', '别的内容')
        archive(self.m, B, '去机场坐火车')
        self.query('机场')
        self.h.vectors = Vectors(self.m.root)
        self.assertIn('原词', self.query('机场', mode='hybrid')['note'])
        def synth(prefix, texts):
            import array
            return [array.array('f', [float('地铁' in t or '机场' in t), 0.0] + [0.0]*766) for t in texts]
        self.assertGreater(self.h.vectors.retry, 0)
        self.h.vectors.retry = 0  # advance past the failed startup's retry window
        self.h.vectors.embed = synth
        self.h.vectors.step(self.h.index)
        page = self.query('机场', mode='hybrid', scope='here', author='user')
        self.assertEqual(['去航站楼搭地铁'], [r['text'] for r in page['items']])
        self.assertEqual('相近', page['items'][0]['match'])
        archive(self.m, A, '取消行程')
        self.assertFalse(self.query('机场', mode='hybrid', scope='here')['items'])

    def test_filter_and_no_side_effects(self):
        archive(self.m, A, '正常', '文件：测试', '/清单', '超'*2000, '> 引用', '口令：不应索引')
        old = self.m.index.read_bytes()
        page = self.query('2026-12')
        self.assertEqual(['正常'], [r['text'] for r in page['items']])
        self.assertEqual(old, self.m.index.read_bytes())
        self.assertEqual([], list((self.m.root / 'usage').iterdir()))
