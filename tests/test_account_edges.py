"""Fresh view fanout, timers, outbox and credential registration boundary."""
import concurrent.futures
import threading
import unittest
from unittest.mock import patch

import account_handoff as hand
import account_login
import account_notice
import private_accounts as pa
import quota_resume
import test_handoff
from private_memory import Conflict
from test_private_history import A


class Edges(unittest.TestCase):
    setUpBase = test_handoff.Handoff.setUpBase
    setUp = test_handoff.Handoff.setUp
    add = test_handoff.Handoff.add
    work = test_handoff.Handoff.work

    def test_stale_views_and_shared_decisions(self):
        def view(i):
            return hand.display(self.m,self.spec,self.now)
        def sample(memory,binding,spec,now):
            self.called.append(binding.slot)
            return pa.Report(binding,now,'exhausted',(dict(minutes=300,used=100,reset_at=self.a),),self.a)
        with patch.object(pa,'check',sample):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                lines = list(pool.map(view,range(100)))
            self.assertTrue(all(x==lines[0] for x in lines))
            self.assertEqual(sorted(self.called),['A','B'])
            self.now+=31
            view(1)
            self.assertEqual(len(self.called),4)
            batch={}
            for i in range(100):
                q=hand.probe(self.m,dict(self.start,key=str(i)),self.now,batch)
                self.assertEqual(q['target'],'A:1')
            self.assertEqual(len(self.called),6)

    def test_slow_alternate_is_not_a_prerequisite_for_original(self):
        gate = threading.Event()
        def delayed(memory,binding,spec,now):
            if binding.slot=='B':
                gate.wait(3)
            return pa.Report(binding,now,'exhausted',(),now+1)
        with patch.object(pa,'check',delayed):
            try:
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    scan = hand.Round({})
                    future = pool.submit(hand.probe,self.m,self.start,self.now,scan)
                    q = future.result(timeout=1)
                    self.assertTrue(q['deferred'])
                    self.assertEqual(q['check'],self.now+6)
                    self.assertFalse(quota_resume.notices(self.start,q))
            finally:
                gate.set()
        self.readings['A']='available'
        self.assertTrue(hand.probe(self.m,q,self.now+7)['ready'])

    def test_slow_selected_account_does_not_starve_another_topic(self):
        gate=threading.Event()
        def delay(m,binding,spec,now):
            if binding.slot=='B':
                gate.wait(2)
            return pa.Report(binding,now,'available',({'minutes':300},))
        pending={}
        slow=dict(self.start,source='B:1',target='B:1',full=True,only=True)
        live=dict(self.start,key='second',full=True,only=True)
        with patch.object(pa,'check',delay), concurrent.futures.ThreadPoolExecutor() as pool:
            try:
                scan=hand.Round(pending)
                late=pool.submit(hand.probe,self.m,slow,self.now,scan)
                self.assertIsNone(late.result(timeout=.8))
                self.assertTrue(hand.probe(self.m,live,self.now,scan)['ready'])
            finally:
                gate.set()
            self.assertTrue(hand.probe(self.m,slow,self.now+5,hand.Round(pending))['ready'])

    def test_incomplete_alternate_windows_withdraw_the_button_until_verified(self):
        offered=hand.probe(self.m,self.start,self.now)
        offered['alternateWindows']=[300,10080]
        self.readings['B']='available'
        visible=hand.choose(self.m,offered,'switch:'+offered['offer'],self.now)
        self.assertEqual(visible['target'],'A:1')
        self.assertEqual(hand.actions(visible),{})
        self.assertEqual(visible['compare'],self.now+300)
        self.assertFalse(hand.probe(self.m,visible,self.now+301).get('offer'))

    def test_durable_first_alert_and_one_later_offer_for_jobs(self):
        self.readings['B']='unknown'
        self.work()
        self.add(nonce='two')
        run=self.q.claim()
        self.assertTrue(self.q.start(run))
        self.q.wait_for_quota(run,[])
        from types import SimpleNamespace
        b=SimpleNamespace(state={'topics':{}},lock=threading.RLock(),host=SimpleNamespace(PORT=1),
                          clock=lambda:self.now,persist=lambda:None)
        quota_resume.jobs(self.q,'unused')
        with patch('telegram_bridge.agy_web_url',return_value=None),patch.object(quota_resume,'notify') as send:
            send.side_effect=OSError('queue offline')
            self.assertRaises(OSError,account_notice.flush,b,self.q)
            first=send.call_args.args[1]
            send.side_effect=None
            send.return_value='queued'
            account_notice.flush(b,self.q)
            self.assertEqual(first,send.call_args.args[1])
            self.assertIn('涉及 2 项',send.call_args.args[2])
            self.assertEqual(len(self.called),2)
            self.now+=310
            self.readings['B']=self.b
            quota_resume.jobs(self.q,'unused')
            account_notice.flush(b,self.q)
            self.assertIn('少等',send.call_args.args[2])
            self.now=self.b+10
            self.readings['B']='available'
            quota_resume.jobs(self.q,'unused')
            account_notice.flush(b,self.q)
            self.assertEqual(send.call_count,3)

    def test_old_task_schema_no_backfill_and_no_automatic_rebinding(self):
        self.add()
        r=self.q.claim()
        with self.q.write() as sql:
            sql.execute('alter table task_runs drop column account')
            sql.execute('alter table task_runs drop column selection')
        self.q.prepare()
        self.q.recover()
        after=self.q.claim()
        self.assertEqual(after['id'],r['id'])
        self.assertIsNone(after['account'])
        self.assertIsNone(after['selection'])

    def test_second_cli_uses_distinct_keychain_and_cannot_silently_use_file(self):
        path=self.m.root.parent/'accounts'/'B-1'
        path.mkdir(parents=True)
        self.assertEqual(account_login.cli(self.m,'A',1),'codex')
        command=account_login.cli(self.m,'B',1)
        self.assertIn('CODEX_HOME='+str(path),command)
        self.assertIn('cli_auth_credentials_store="keyring"',command)
        (path/'auth.json').touch()
        self.assertRaises(Conflict,account_login.cli,self.m,'B',1)
