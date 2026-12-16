"""Private dual-account dispatch. No real credentials, real inference or external notifications."""
import dataclasses
import unittest
from unittest.mock import patch

import private_accounts as pa
import account_handoff as hand
import private_controls
import quota_resume
import test_task_runtime
from private_memory import Conflict
from test_private_history import A, B


class Handoff(unittest.TestCase):
    setUpBase = test_task_runtime.TasksTest.setUpBase
    add = test_task_runtime.TasksTest.add

    def setUp(self):
        test_task_runtime.TasksTest.setUp(self)
        self.pair = {s:pa.Binding(s,1,pa.fingerprint('user'+s),pa.fingerprint('workspace'+s),'codex') for s in 'AB'}
        pa.publish(self.m,self.pair,0)
        self.spec = 'gpt-6.3-astra:low'
        self.start = hand.initial('one',self.pair,'A:1',self.spec)
        self.a,self.b = self.now+36000,self.now+7200
        self.readings = {'A':self.a,'B':self.b}
        self.called = []
        def check(m,binding,spec,now):
            self.called.append(binding.slot)
            value = self.readings[binding.slot]
            if isinstance(value,str):
                return pa.Report(binding,now,value,({'minutes':300},))
            return pa.Report(binding,now,'exhausted',({'minutes':300},),value)
        self.enterContext(patch.object(pa,'check',check))

    def probe(self,q=None):
        return hand.probe(self.m,q or self.start,self.now)

    def test_both_wait_or_ignore(self):
        q = self.probe()
        self.assertIn('切到 B，恢复后继续',hand.actions(q).values())
        self.assertIn('8 小时',q['note'])
        self.assertEqual((q['target'],q['reset']),('A:1',self.a))
        only = hand.choose(self.m,q,'only:'+q['offer'],self.now)
        self.assertFalse(hand.actions(only))
        self.readings['B'] = 'available'
        self.now = self.b+5
        q = self.probe(q)
        self.assertFalse(q['ready'])
        self.assertIn('切到 B，立即继续',hand.actions(q).values())
        self.readings['A'] = 'available'
        self.now = self.a+5
        self.called.clear()
        self.assertTrue(self.probe(only)['ready'])
        self.assertEqual(self.called,['A'])

    def test_no_recommendation_if_not_better_or_not_verified(self):
        for value in (self.a,self.a+1,None,'login','unknown','stale','unsupported'):
            self.readings['B'] = value
            q = self.probe()
            self.assertFalse(hand.actions(q))
            self.assertEqual(q['reset'],self.a)
        self.readings.update(A='available',B='available')
        q = self.probe()
        self.assertEqual(q['check'],self.now+60)
        self.assertFalse(q['ready'])
        self.assertTrue(self.probe(q)['held'])

    def test_click_rechecks_deterioration_improvement_and_revocation(self):
        q = self.probe()
        choose = lambda current:hand.choose(self.m,current,'switch:'+current['offer'],self.now)
        self.readings['B']='available'
        ready = choose(q)
        self.assertTrue(ready['ready'])
        self.assertEqual(ready['target'],'B:1')
        immediate = self.probe()
        self.readings['B']=self.b
        self.assertEqual(choose(immediate)['target'],'A:1')
        self.readings['A']='available'
        self.assertEqual(choose(q)['target'],'A:1')
        self.readings['A']=self.a
        self.readings['B']=self.b+1
        self.assertEqual(choose(q)['target'],'A:1')
        pa.revoke(self.m,1)
        self.assertTrue(self.probe(ready)['held'])
        with self.assertRaises(Conflict):
            pa.publish(self.m,self.pair,0)

    def test_registration_is_atomic_and_owners_are_distinct(self):
        for key in ('owner','user','scope'):
            changed = dict(self.pair)
            changed['B'] = dataclasses.replace(changed['B'],**{key:'different' if key=='scope' else getattr(changed['A'],key)})
            self.assertRaises(Conflict,pa.publish,self.m,changed,1)
        self.assertEqual(pa.bindings(self.m),self.pair)
        self.assertEqual(pa.preference(self.m,A),'A:1')

    def work(self):
        pid = self.add()
        run = self.q.claim()
        self.assertEqual(run['account'],'A:1')
        self.assertTrue(self.q.start(run))
        self.q.wait_for_quota(run,[])
        return pid,run

    def test_background_only_this_occurrence_and_never_model(self):
        pid,run = self.work()
        with patch.object(quota_resume,'notify'):
            quota_resume.jobs(self.q,'unused')
        status = private_controls.execute(self.m,A,{},ui=True)['jobs'][0]
        action = next(k for k in status['choices'] if k.startswith('switch:'))
        body = dict(op='handoff',id=pid,choice=action)
        self.assertRaises(Conflict,private_controls.execute,self.m,A,body,ui=False)
        self.assertRaises(Conflict,private_controls.execute,self.m,B,body,ui=True)
        result = private_controls.execute(self.m,A,body,ui=True)
        self.assertIn('已选 B',result['jobs'][0]['status'])
        self.assertRaises(Conflict,private_controls.execute,self.m,A,body,ui=True)
        self.now = self.b+6
        self.readings.update(A='available',B=self.now+500)
        with patch.object(quota_resume,'notify'):
            quota_resume.jobs(self.q,'unused')
            self.assertIsNone(self.q.claim())
            self.now+=510
            self.readings['B']='available'
            quota_resume.jobs(self.q,'unused')
        resumed = self.q.claim()
        self.assertEqual((resumed['id'],resumed['account']),(run['id'],'B:1'))
        self.assertNotEqual(resumed['generation'],run['generation'])
        self.assertEqual(pa.preference(self.m,A),'A:1')
        self.assertIsNone(self.q.claim())

    def test_late_click_cannot_undo_stop(self):
        pid,run = self.work()
        with patch.object(quota_resume,'notify'):
            quota_resume.jobs(self.q,'unused')
        q = self.q.list(A)[0]['result']['quota']
        decision = hand.choose(self.m,q,'switch:'+q['offer'],self.now)
        self.q.control(A,pid,'stop')
        self.assertFalse(hand.save_job(self.q,run,q,decision))
        self.assertIsNone(self.q.claim())
