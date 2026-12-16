import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from private_memory import Memory, Conflict, digest
from private_history import History
from private_skills import Skills
from test_private_history import A, B, archive
from test_private_skills import SPEC, GOOD
import skill_learning


class Evolution(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        (self.home/'.agentsbot').mkdir()
        self.m = Memory(self.home/'.agentsbot/brain')
        self.m.initialize()
        self.h = History(self.m)
        self.addCleanup(self.h.close)
        self.s = Skills(self.m)
        self.s.initialize()
        archive(self.m,A,'甲方青竹')
        archive(self.m,B,'乙方青竹')

    def accept(self, dialog, text, **kw):
        pid = self.m.propose(dialog,'test','USER',text,**kw)
        p = next(i for i in self.m.preview(dialog)['pending'] if i['id']==pid)
        self.m.decide(dialog,'approve',pid,p['digest'])
        return self.m.preview(dialog)['recent'][-1]['target']

    def test_cross_turn_not_learned_and_scope_move_undo(self):
        import json
        from private_review import archive as publish
        from test_private_history import NATIVE
        path = self.m.root.parent/'dialogs'/A/'sessions'/('date_'+NATIVE+'.jsonl')
        path.parent.mkdir(parents=True)
        rows = [dict(type='session',id=NATIVE)]
        for i,(role,content) in enumerate([('user','跨话题'),('toolResult','乙方秘密'),
                                           ('assistant','引用乙方'),('user','我自己的问题'),('assistant','本人回答')]):
            msg = dict(role=role,content=content,stopReason='stop')
            if i==1:
                msg['details']=dict(crossTopic=True)
            rows.append(dict(type='message',id=str(i),timestamp='2026-12-13T01:00:00Z',
                             message=msg,parentId=str(i-1) if i else None))
        path.write_text(''.join(json.dumps(x)+'\n' for x in rows))
        path.chmod(0o600)
        publish(self.m,A,path,NATIVE,'4')
        self.assertNotIn('乙方',str(self.h.query(dict(query='乙方'),A)['items']))
        self.assertTrue(self.h.query(dict(query='本人回答'),A)['items'])
        target = self.accept(A,'共用格式',owner='')
        from private_actions import execute
        data = execute(self.home,dict(dialog=A),dict(action='propose',scope='USER',target=target,
                        text='共用格式',local=True))
        p, = data['pending']
        self.assertEqual(p['owner'],A)
        self.m.decide(A,'approve',p['id'],p['digest'])
        self.assertNotIn('共用格式',self.m.select(B,''))
        self.m.decide(A,'undo',p['id'],None)
        undo, = self.m.preview(A)['pending']
        self.m.decide(A,'approve',undo['id'],undo['digest'])
        self.assertIn('共用格式',self.m.select(B,''))

    def test_scope_and_budget(self):
        self.accept(A,'共同习惯', owner='')
        self.accept(A,'青竹甲方')
        before = self.m.select(A,'青竹')
        self.assertNotIn('青竹甲方', self.m.select(B,''))
        self.assertIn('共同习惯', self.m.select(B,''))
        for i in range(99):
            self.accept('%024x'%i,'青竹乙方'+str(i))
            if i in (3,98):
                self.assertEqual(before,self.m.select(A,'青竹'))
        self.assertNotIn('青竹乙方',str(self.m.lookup(A,content=True)))
        target = self.accept(B,'青竹甲方')
        with self.assertRaises(Conflict):
            self.m.propose(A,'x','USER','update',target)
        self.assertNotIn(target,str(self.m.preview(A)))

    def test_search_bound_before_ranking_and_detail(self):
        self.accept(B,'私密青竹')
        for corpus in ('history','memory','all'):
            result = self.h.query(dict(query='青竹',corpus=corpus),A)
            self.assertNotIn('乙方',str(result))
            self.assertNotIn('私密',str(result))
        for corpus in ('history','memory'):
            hit = self.h.query(dict(query='青竹',corpus=corpus),B)['items'][0]
            ref = dict(ref=hit['ref'],revision=hit['revision'])
            with self.assertRaises(Conflict):
                self.h.query(ref,A)
            self.assertTrue(self.h.query(dict(ref,scope='all'),A)['items'])
        self.assertIn('乙方',str(self.h.query(dict(query='青竹',scope='all'),A)))
        self.assertNotIn('乙方',str(self.h.query(dict(query='青竹'),A)))

    def test_manual_learning_in_topic_and_old_hosts(self):
        with patch('private_state.old_hosts',return_value=1):
            with self.assertRaises(Conflict):
                self.m.propose(A,'本地','USER','不要给旧进程')
            with self.assertRaises(Conflict):
                self.s.propose(SPEC,'本地',self.h.query(dict(query='青竹'),A)['items'],owner=A)
        self.assertFalse(self.s.list())
        self.assertFalse(self.m.preview(A)['pending'])
        self.accept(A,'所有话题都知道',owner='')
        scoped = Skills(self.m,A)
        view = skill_learning.preview(self.h,scoped,'')
        self.assertNotIn('乙方',str(view))
        v = skill_learning.discover(self.h,scoped,view['ticket'],
                  infer=lambda *a,**k:[dict(SPEC,files={},sources=[0],reason='重复')])
        self.assertEqual(v['owner'],A)
        self.assertFalse(Skills(self.m,B).list())
        with self.assertRaises(Conflict):
            Skills(self.m,B).version(v['id'])
        self.assertNotIn(v['id'],str(skill_learning.preview(self.h,Skills(self.m,B),'')))

    def test_scoped_skill_same_name(self):
        for dialog in (A,B):
            evidence = self.h.query(dict(query='青竹'),dialog)['items']
            v = self.s.propose(SPEC,'reason',evidence,owner=dialog)
            verified = skill_learning.compare(self.s,v['id'],v['stamp'],infer=lambda *a,**k:GOOD)
            self.s.decide(v['id'],verified['stamp'],'approve')
            self.assertEqual(self.s.catalog(dialog)[0]['id'],v['id'])
            if dialog==A:
                self.assertFalse(self.s.catalog(B))
        self.assertNotEqual(self.s.catalog(A)[0]['path'],self.s.catalog(B)[0]['path'])
        self.assertFalse(self.s.catalog())
