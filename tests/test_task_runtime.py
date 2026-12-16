"""Disposable ledger, real locking and workers. Never point at a user's PI credentials."""
import json
import threading
import time
import unittest
from pathlib import Path
import test_evolution
from test_private_history import A,B,archive
from private_memory import Conflict
import private_state
from task_runtime import Tasks, Runtime
from private_learning import candidates, decide, summary


class TasksTest(unittest.TestCase):
    setUpBase = test_evolution.Evolution.setUp

    def setUp(self):
        self.setUpBase()
        private_state.migrate(self.m,private_state.migrate(self.m)['digest'])
        self.now = 1820000000
        self.m.clock = lambda:self.now
        self.q = Tasks(self.m)
        self.q.prepare()
        self.goal = dict(goal='整理昨日数据，列出异常记录',accept='列出处数',mode='analysis')

    def add(self,dialog=A,nonce='abc',**fields):
        return self.q.add(dialog,nonce,dict(self.goal,**fields))

    def test_once_restart_claim_and_receipts(self):
        p = self.add()
        self.assertEqual(p,self.add())
        self.assertFalse(self.q.list(B))
        self.assertIsNone(self.q.claim(B))
        r = self.q.claim()
        self.assertEqual(r['model'],'gpt-6.3-astra:low')
        self.assertIsNone(self.q.claim())
        self.q.recover()
        again = self.q.claim()
        self.assertEqual(r['id'],again['id'])
        self.assertFalse(self.q.start(r))
        self.assertTrue(self.q.start(again))
        self.q.recover()
        self.assertIsNone(self.q.claim())
        self.assertEqual(self.q.list(A)[0]['phase'],'unknown')
        self.assertEqual(self.q.list(A)[0]['id'],p)
        unknown = self.q.outgoing()
        self.assertEqual(unknown['phase'],'unknown')
        self.q.receipt(unknown,'sent',123)
        self.add(nonce='second')
        run = self.q.claim()
        self.q.start(run)
        self.q.finish(run,'done',dict(text='ready'))
        self.q.recover()
        self.assertIsNone(self.q.claim())
        delivery = self.q.outgoing()
        self.q.receipt(delivery,'ready',error='429',delay=66)
        self.now+=60
        self.assertIsNone(self.q.outgoing())
        self.now+=6
        self.assertEqual(self.q.outgoing()['id'],run['id'])
        self.q.recover()
        self.assertIsNone(self.q.outgoing())
        self.assertIsNone(self.q.claim())

    def test_cycles_overlap_sleep_and_stop(self):
        p = self.add(every=120,at=self.now+120)
        self.assertIsNone(self.q.claim())
        self.now+=1000
        r = self.q.claim()
        self.assertTrue(self.q.start(r))
        self.now+=300
        self.assertIsNone(self.q.claim())
        with self.assertRaises(Conflict):
            self.q.control(B,p,'pause')
        self.q.control(A,p,'pause')
        self.assertEqual(self.q.list(A)[0]['phase'],'running')
        self.q.control(A,p,'stop')
        self.q.finish(r,'done',dict(text='late'))
        self.assertEqual(self.q.list(A)[0]['phase'],'stopped')
        self.assertIsNone(self.q.claim())
        self.q.control(A,p,'resume')
        self.now+=120
        next_run = self.q.claim()
        self.assertNotEqual(r['id'],next_run['id'])
        self.assertIsNone(self.q.claim())

    def test_correction_acts_only_on_new_evidence(self):
        self.add(event='correction')
        archive(self.m,A,'甲方青竹','回复','不对，请改成红色。','好')
        self.q.scan()
        self.now+=6
        rows = []
        def infer(data,model,**kwargs):
            rows.append(data['order']['material'])
            return dict(text='ok')
        rt = Runtime(self.q,infer=infer)
        rt.step()
        rt.join()
        self.assertEqual(1,len(rows))
        self.assertNotIn('甲方青竹',str(rows))
        archive(self.m,A,'甲方青竹','回复','不对，请改成红色。','好','谢谢')
        self.q.scan()
        self.now+=6
        rt.step()
        rt.join()
        self.assertEqual(len(rows),1)

    def test_file_stability(self):
        f = self.home/'proof.txt'
        f.write_text('before')
        self.add(watch=str(f))
        self.assertIsNone(self.q.claim())
        f.write_text('new result')
        self.assertIsNone(self.q.claim())
        self.now+=6
        r = self.q.claim()
        self.assertIsNotNone(r)
        self.q.start(r)
        f.write_text('own output')
        self.q.finish(r,'done',dict(text='ok'))
        self.now+=12
        self.assertIsNone(self.q.claim())

    def test_workers_free_foreground_and_cancel(self):
        waiting = threading.Barrier(3)
        release = threading.Event()
        self.add()
        self.add(B,'second')
        def fake(rows,model,**opts):
            waiting.wait(5)
            release.wait(5)
            return dict(text='核实完毕')
        rt = Runtime(self.q,infer=fake)
        try:
            rt.step()
            waiting.wait(5)
            self.assertEqual(len(self.m.preview(A)['active']),1)
            self.assertEqual(self.q.list(B)[0]['phase'],'running')
            self.q.control(B,self.q.list(B)[0]['id'],'stop')
        finally:
            release.set()
            rt.join()
        self.assertEqual(self.q.list(A)[0]['phase'],'done')
        self.assertEqual(self.q.list(B)[0]['phase'],'stopped')

    def test_busy_idle_work_yields_and_rechecks_without_rebilling(self):
        self.q.housekeeping(A,True)
        archive(self.m,A,'甲方青竹','回复','明确纠正一下这个日期')
        self.q.scan()
        self.now+=1801
        calls = []
        busy = [True]
        def infer(rows,model,**opts):
            calls.append(model)
            return dict(ideas=[],summary='还需要核对日期')
        rt = Runtime(self.q,infer=infer,busy=lambda dialog:busy[0])
        rt.step()
        rt.join()
        self.assertFalse(calls)
        busy[0] = False
        self.now+=1801
        rt.step()
        rt.join()
        self.assertEqual(len(calls),1)
        archive(self.m,A,'甲方青竹','回复','明确纠正一下这个日期')
        self.q.scan()
        self.now+=1801
        rt.step()
        rt.join()
        self.assertEqual(len(calls),1)
        self.assertTrue(summary(self.m,A))
        archive(self.m,A,'不同分支')
        self.assertFalse(summary(self.m,A))

    def test_torn_schema_and_stale_generation(self):
        with self.q.write() as sql:
            sql.execute('alter table task_runs rename to missing_runs')
        with self.assertRaises(Conflict):
            self.q.prepare()

    def test_partial_decision_reopens_only_uncommitted_remainder(self):
        from unittest.mock import patch
        from test_private_skills import GOOD,SPEC
        from private_skills import Skills
        import skill_learning
        self.m.propose(A,'本人','USER','每次给出处')
        v = self.s.propose(SPEC,'改方法',self.h.query(dict(query='青竹'),A)['items'],owner=A)
        skill_learning.compare(self.s,v['id'],v['stamp'],infer=lambda *a,**k:GOOD)
        card = candidates(self.m,A)
        self.assertEqual(2,len(card['items']))
        with patch.object(Skills,'decide',side_effect=OSError('disk')),self.assertRaises(Conflict):
            decide(self.m,A,card,'approve')
        self.assertIn('每次给出处',self.m.select(A,''))
        self.assertFalse(self.s.catalog(A))
        with self.assertRaises(Conflict):
            decide(self.m,A,card,'approve')
        left = candidates(self.m,A)
        self.assertEqual(1,len(left['items']))
        decide(self.m,A,left,'approve')
        self.assertEqual(self.s.catalog(A)[0]['id'],v['id'])
        self.assertFalse(candidates(self.m,A)['items'])

    def test_idle_candidate_real_comparison_and_regression(self):
        from test_private_skills import GOOD,SPEC
        self.q.housekeeping(A,True)
        archive(self.m,A,'甲方青竹','答复','不对，整理笔记要引用出处，已经说过两次了。')
        self.q.scan()
        self.now+=1801
        calls = []
        def infer(rows,model,**kwargs):
            calls.append(model)
            if 'previous' in rows:
                return dict(summary='重新整理',ideas=[],learn=True)
            if 'methods' in rows:
                return [dict(SPEC,files={},sources=[1],reason='本人重复纠正')]
            return GOOD
        rt = Runtime(self.q,infer=infer)
        rt.step()
        rt.join()
        self.assertEqual(len(calls),4)
        self.assertEqual(calls[-1],calls[-2])
        card = candidates(self.m,A)
        self.assertEqual(len(card['items']),1)
        self.assertTrue(card['items'][0]['ready'])
        self.assertFalse(self.s.catalog(A))
        self.assertFalse(candidates(self.m,B)['items'])
        decide(self.m,A,card,'approve')
        self.assertTrue(self.s.catalog(A))
        self.assertFalse(self.s.catalog(B))
        from private_review import preview
        self.assertEqual(preview(self.m,A)['count'],1)

    def test_idle_evidence_and_decision(self):
        self.q.housekeeping(A,True)
        archive(self.m,A,'甲方青竹','答复','纠正：以后每次给出统计口径和确切日期。')
        self.q.scan()
        self.assertIsNone(self.q.claim())
        self.now+=1801
        calls = []
        def fake(rows,model,**opts):
            calls.append(rows)
            return dict(summary='核对到第二页，还差页码。',ideas=[dict(source=rows['rows'][-1]['ref'],
                scope='USER',text='注明统计口径和日期')])
        rt = Runtime(self.q,infer=fake)
        rt.step()
        rt.join()
        rt.step()
        rt.join()
        self.assertEqual(len(calls),1)
        self.assertNotIn('乙方',str(calls))
        self.assertIn('第二页',summary(self.m,A))
        self.assertNotIn('第二页',summary(self.m,B))
        self.assertNotIn('统计口径',self.m.select(A,''))
        card = candidates(self.m,A)
        with self.assertRaises(Conflict):
            decide(self.m,B,card,'approve')
        decide(self.m,A,card,'approve')
        self.assertIn('统计口径',self.m.select(A,''))
        self.assertFalse(summary(self.m,A))
        self.assertNotIn('统计口径',self.m.select(B,''))
        self.assertFalse(candidates(self.m,A)['items'])
