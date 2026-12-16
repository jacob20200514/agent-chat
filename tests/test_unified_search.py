"""Read-only experience source, projections, joint queries and revision-bound reads."""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading
import unittest

from private_history import History
from private_memory import Conflict, Memory
from test_private_history import A, archive


def library(home, count=1):
    root = home/'.agentsbot/experience'
    meta = root/'.retrieval'
    meta.mkdir(parents=True)
    source = "trader's experience/rules/demo.md"
    path = root/source
    path.parent.mkdir(parents=True)
    body = '开头说明\n'
    cards = []
    for i in range(1, count+1):
        cid = 'm'+str(i)
        ident = sha256((source+'#'+cid).encode()).hexdigest()[:12]
        cards.append(dict(file_path=source, id=ident, card_id=cid, title='泡茶'+str(i),
                          tags=['茶叶'], kind='rule', search_weight=1.3))
        body += f'### M{i} 泡茶{i}\n青竹 碧螺春 {i}\n'
    path.write_text(body)
    (meta/'catalog.jsonl').write_text(''.join(json.dumps(c)+'\n' for c in cards))
    (meta/'title_aliases.json').write_text(json.dumps(dict(
        mappings={c['id']:dict(queries=['冲饮'+c['card_id']]) for c in cards},
        manual_overrides={'杯中绿意':dict(ids=[cards[0]['id']])})))
    (meta/'tag_dictionary.json').write_text(json.dumps(dict(groups={'tea':dict(canonical='茶叶',aliases=['茗香'])})))
    return path


class Unified(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        (self.home/'.agentsbot').mkdir()
        self.m = Memory(self.home/'.agentsbot/brain')
        self.m.initialize()
        self.h = History(self.m)
        self.addCleanup(self.h.close)

    def find(self, query, corpus='knowledge', **kw):
        return self.h.query(dict(query=query, corpus=corpus, **kw), A)

    def test_sources_and_revision(self):
        path = library(self.home)
        archive(self.m, A, '青竹 这是本人说的')
        before = self.m.index.read_bytes()
        self.assertEqual([], self.h.query(dict(query='碧螺春'))['items'])
        hit, = self.find('碧螺春')['items']
        self.assertEqual(hit['corpus'], 'knowledge')
        self.assertIn('m1',hit['label'])
        self.assertIn('demo.md',hit['label'])
        self.assertIn('开头说明', self.find('开头说明')['items'][0]['text'])
        ids = dict(ref=hit['ref'], revision=hit['revision'], single=True)
        self.assertEqual(self.h.query(ids)['items'][0]['text'], hit['text'])
        self.assertEqual({'history','knowledge'}, {r['corpus'] for r in self.find('青竹','all')['items']})
        self.assertEqual('memory', self.find('私人助手','memory')['items'][0]['corpus'])
        path.write_text(path.read_text().replace('碧螺春','水仙'))
        with self.assertRaises(Conflict):
            self.h.query(ids)
        self.assertFalse(self.find('碧螺春')['items'])
        self.assertEqual(self.find('水仙')['items'][0]['ref'],hit['ref'])
        path.unlink()
        self.assertFalse(self.find('水仙')['items'])
        self.assertIn('不完整', self.find('青竹','all')['note'])
        self.assertEqual(before,self.m.index.read_bytes())

    def test_paging_terms_and_degraded(self):
        path = library(self.home,26)
        first = self.find('青竹')
        self.assertEqual(len(first['items']),20)
        self.assertEqual(len(self.find('青竹',cursor=first['next'])['items']),6)
        self.assertFalse(self.find('茗香')['items'])
        for word in ('茗香','杯中绿意','冲饮m1'):
            data = self.find(word,mode='hybrid')
            self.assertIn('语义',data['note'])
            self.assertIn('demo.md', data['items'][0]['label'])
        path.write_text(path.read_text()+'新追加\n')
        with self.assertRaises(Conflict):
            self.find('青竹',cursor=first['next'])
        with self.assertRaises(Conflict):
            self.find('青竹','all',author='user')

    def test_active_memory_and_no_automatic_learning(self):
        import private_global
        from private_state import migrate
        migrate(self.m, migrate(self.m)['digest'])
        library(self.home)
        archive(self.m,A,'只看这条')
        self.find('青竹')
        self.assertEqual(private_global.preview(self.m,self.h,backfill=True)['count'],1)
        self.m.clock = lambda: 100
        pid = self.m.propose(A,'fixture','USER','青竹 本周临时例外',expires=110)
        self.assertFalse(self.find('本周临时例外','all')['items'])
        self.m.decide(A,'approve',pid,self.m.preview(A)['pending'][0]['digest'])
        hit, = self.find('本周临时例外','memory')['items']
        archive(self.m,A,'青竹 本人留言')
        self.assertEqual({'knowledge','history','memory'},
                         {r['corpus'] for r in self.find('青竹','all')['items']})
        self.m.clock = lambda: 111
        with self.assertRaises(Conflict):
            self.h.query(dict(ref=hit['ref'],revision=hit['revision']))

    def test_no_stale_content_outside_source(self):
        path = library(self.home)
        path.write_text(path.read_text()+'口令：不要带入\n'+'甲'*3200+'文章最深处\n')
        row, = self.find('文章最深处')['items']
        self.assertIn('文章最深处', row['text'])
        self.assertFalse(self.find('不要带入')['items'])
        outside = self.home/'outside'
        path.rename(outside)
        path.symlink_to(outside)
        self.assertFalse(self.find('文章最深处')['items'])
        with self.assertRaises(Conflict):
            self.h.query(dict(ref=row['ref'],revision=row['revision']))

    def test_incremental_projection_and_background_worker(self):
        from private_vectors import Vectors
        import array
        ready = threading.Event()
        path = library(self.home,3)
        archive(self.m,A,'私有聊天')
        self.h.vectors = Vectors(self.home)
        def embed(prefix,texts):
            if any('泡茶' in t for t in texts):
                ready.set()
            return [array.array('f',[float('泡茶' in t or '茶具' in t)]+[0.]*767) for t in texts]
        self.h.vectors.embed = embed
        stop = threading.Event()
        worker = threading.Thread(target=self.h.maintain,args=(stop,))
        worker.start()
        try:
            self.assertTrue(ready.wait(5))
        finally:
            stop.set()
            self.h.wake.set()
            worker.join(5)
        data = self.find('茶具',mode='hybrid')
        self.assertEqual(len(data['items']),3)
        self.assertEqual('相近',data['items'][0]['match'])
        path.write_text(path.read_text().replace('碧螺春 2','普洱 2'))
        result = self.find('普洱',mode='hybrid')
        self.assertIn('3/4',result['note'])
        self.assertEqual('精确',result['items'][0]['match'])
        self.assertEqual(self.h.query(dict(query='泡茶'))['items'],[])
        self.assertFalse(self.h.topics('泡茶'))

    def test_weak_semantic_hit_in_large_knowledge_corpus(self):
        # A long document can match generic phrasing with no supporting evidence.
        from private_vectors import Vectors
        import array
        library(self.home)
        self.h.vectors = Vectors(self.home)
        def embed(prefix,texts):
            return [array.array('f', [.551, (1-.551**2)**.5] + [0.]*766)
                    if '水獭队服' in s else array.array('f',[1.]+[0.]*767) for s in texts]
        self.h.vectors.embed = embed
        self.find('青竹')
        self.h.vectors.step(self.h.knowledge)
        self.assertFalse(self.find('水獭队服',mode='hybrid')['items'])
        self.assertTrue(self.find('青竹',mode='hybrid')['items'])

    def test_bad_metadata_and_recovery(self):
        library(self.home)
        tags = self.h.knowledge.root/'.retrieval/tag_dictionary.json'
        before = tags.read_text()
        archive(self.m,A,'青竹')
        tags.write_text('{"groups":[]}')
        broken = self.find('青竹','all')
        self.assertEqual(['history'],[r['corpus'] for r in broken['items']])
        self.assertIn('不可用',broken['note'])
        self.assertIsNotNone(self.h.knowledge.problem)
        tags.write_text(before)
        self.assertEqual(len(self.find('青竹')['items']),1)
        self.assertIsNone(self.h.knowledge.problem)

    def test_skill_cli_uses_service_with_only_knowledge(self):
        import contextlib
        import io
        import types
        import time
        import private_recall
        import experience_lookup
        library(self.home)
        archive(self.m,A,'青竹 不应出现在经验库命令行')
        stop = threading.Event()
        bridge = types.SimpleNamespace(history=self.h,home=self.home,stopped=stop)
        worker = threading.Thread(target=private_recall.serve,args=(bridge,))
        worker.start()
        try:
            for _ in range(100):
                if (self.m.root/'recall.json').is_file():
                    break
                time.sleep(.02)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                experience_lookup.lookup(self.m,['青竹','冲饮m1'])
            self.assertEqual(out.getvalue().count('demo.md'),1)
            self.assertNotIn('不应出现在',out.getvalue())
            self.assertIn('语义',out.getvalue())
        finally:
            stop.set()
            self.h.wake.set()
            worker.join(8)
        self.assertFalse(worker.is_alive())

    def test_unavailable_source_does_not_mask_history(self):
        archive(self.m,A,'青竹')
        self.assertIn('不可用', self.find('青竹')['note'])
        self.assertEqual(['青竹'],[r['text'] for r in self.find('青竹','all')['items']])
        self.assertEqual(['青竹'],[r['text'] for r in self.h.query(dict(query='青竹'))['items']])
