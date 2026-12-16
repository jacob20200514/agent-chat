"""Isolated native records, durable Bridge state, real worker and DB; no paid providers or mail."""
import json
import unittest
from unittest.mock import patch

import recovery
import server
import telegram_bridge
import test_recovery
import test_task_runtime
from test_private_history import A


class Quota(unittest.TestCase):
    append = staticmethod(test_recovery.HistoryTest.append)

    def setUp(self):
        test_recovery.HistoryTest.setUp(self)
        self.now = 1797220000
        self.bridge.clock = lambda:self.now
        self.t.update(phase='active',interrupted=None,bound_at=(self.now-20)*1000,last_reply=None)
        self.bridge.verified.set()
        self.seen = dict(session={},raw='',working=False)
        self.calls = []
        self.notes = []

    def pi_error(self, text='Codex error: The usage limit has been reached'):
        self.t.update(agent='pi',anchor=recovery.record(self.home,'pi',self.pi))
        self.append(self.pi,dict(id='err',parentId='old',type='message',timestamp=self.now*1000,
                    message=dict(role='assistant',provider='openai-codex',stopReason='error',
                                 model='astra',content=[],errorMessage=text)))
        item = recovery.record(self.home,'pi',self.pi)
        item.update(model_provider='openai-codex',model='astra',effort='low')
        return self.track(item)

    def track(self,item):
        with patch.object(recovery,'capture',return_value=item):
            self.bridge.recovery.track(self.t,self.seen,self.t['rev'])
        return item

    def codex_error(self,unsafe=False):
        if unsafe:
            self.append(self.codex,dict(type='response_item',payload=dict(type='function_call',call_id='missing')))
        self.append(self.codex,dict(type='event_msg',timestamp=self.now*1000,payload=dict(type='task_complete',
            turn_id='a',root_turn_id='a',error=dict(codex_error_info='usage_limit_exceeded'))))
        item = recovery.record(self.home,'codex',self.codex)
        item.update(model='astra',effort='high')
        return self.track(item)

    def tick(self,windows,identity='one'):
        import quota_resume as qr
        def read(*a):
            self.calls.append(self.now)
            if windows is None:
                raise RuntimeError('offline')
            return identity,[dict(used=u,reset_at=r,minutes=m) for u,r,m in windows]
        with patch.object(qr,'read',read), patch.object(qr,'notify',side_effect=lambda *a:self.notes.append(a)):
            qr.tick(self.bridge)

    def test_pi_multiple_windows_restart_and_submit_once(self):
        item = self.pi_error()
        self.assertTrue(self.t.get('quota'))
        self.tick([(100,self.now+3600,300),(100,self.now+36000,10080)])
        self.assertEqual(self.t['quota']['reset'],self.now+36000)
        self.assertIn('北京',self.bridge.recovery.card(self.t)['note'])
        self.now += 4000
        self.bridge = telegram_bridge.Bridge(server,None,42,home=self.home,clock=lambda:self.now)
        self.bridge.verified.set()
        self.t = self.bridge.topic(7)
        self.tick([])
        self.assertEqual(len(self.calls),1)
        self.now += 33000
        self.tick(None)
        self.assertFalse(self.t.get('sending'))
        self.now += 600
        row = dict(name='demo',pane='old',run='oldpid',agent='pi',created=1,state='idle',
                   dead=False,attached=False,_agent_process=(1,1))
        with (patch.object(server,'find_session',return_value=row),patch.object(server,'screen',return_value=''),
              patch.object(server,'pi_editor_text',return_value=''),patch.object(recovery,'capture',return_value=item),
              patch.object(recovery,'pi_identity',return_value=(str(self.pi),self.sid,str(self.home),'err','idle')),
              patch('agent_restart.pane',return_value='%1'),patch.object(server,'deliver_message',return_value=(200,{})) as send):
            row['attached']=True
            self.tick([(1,self.now+600,300),(9,self.now+86400,10080)])
            send.assert_not_called()
            row['attached']=False
            self.now+=120
            self.tick([(1,self.now+600,300),(9,self.now+86400,10080)])
            self.tick([])
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.args[1]['text'],recovery.CONTINUE)
            self.assertTrue(self.t['sending'])
        self.assertEqual(len(self.notes),2)
        self.assertNotIn('Fixture',str(self.notes))

    def test_codex_settled_quota_cancel_and_no_rearming(self):
        item = self.codex_error()
        self.assertEqual(item['state'],'error')
        self.assertTrue(self.t.get('quota'))
        self.tick([(100,self.now+300,300)])
        self.bridge.recovery.perform(self.t['rev'],'cancel_timer')
        self.track(item)
        self.now+=600
        self.tick([])
        self.assertFalse(self.t.get('quota'))
        self.assertEqual(len(self.calls),1)
        self.assertIn('continue',self.bridge.recovery.card(self.t)['actions'])

    def test_unsettled_codex_tool_does_not_replay(self):
        self.assertEqual(self.codex_error(True)['state'],'unknown')
        self.assertFalse(self.t.get('quota'))

    def test_nonquota_and_old_errors(self):
        self.pi_error('HTTP 429: rate limit exceeded')
        self.assertFalse(self.t.get('quota'))
        self.t['bound_at'] = (self.now+60)*1000
        self.codex_error()
        self.assertFalse(self.t.get('quota'))

    def test_fresh_login_is_never_used_to_resume_a_different_owner(self):
        import quota_resume as qr
        # Only the account_id metadata, not credentials.
        (self.home/'.codex/auth.json').write_text(json.dumps(dict(tokens=dict(account_id='account-one'))))
        (self.home/'.pi/agent/auth.json').write_text(json.dumps({'openai-codex':dict(accountId='account-two')}))
        with patch('model_catalogs.codex_usage') as reader:
            self.assertEqual(qr.read(self.home,'fixture','pi'),(None,[]))
            reader.assert_not_called()

    def test_lg_enqueue_failure_is_durable_without_reprobing(self):
        import quota_resume as qr
        self.pi_error()
        with (patch.object(qr,'read',return_value=('one',[dict(minutes=300,used=100,reset_at=self.now+300)])) as read,
              patch('private_health.subprocess.run') as send):
            send.side_effect = [OSError('local queue down'),type('Result',(),{'stdout':'{"status":"queued","request_id":"id"}'})()]
            qr.tick(self.bridge)
            self.assertEqual(len(self.t['quota_notices']),1)
            qr.tick(self.bridge)
            self.assertEqual(self.t['quota_notices'],[])
            self.assertEqual(read.call_count,1)
            self.assertEqual(send.call_args_list[0].args,send.call_args_list[1].args)
            self.assertNotIn('Fixture',str(send.call_args))
            self.assertIn('工作 Bot',str(send.call_args))

    def test_no_window_cannot_release_and_future_reset_never_means_full(self):
        self.pi_error()
        self.tick([(100,None,10080)])
        self.now+=360
        self.tick([])
        self.assertFalse(self.t.get('sending'))
        self.assertTrue(self.t['quota']['check']>self.now)

    def test_disconnected_codex_recovers_only_its_frozen_history(self):
        self.codex_error()
        self.tick([(100,self.now+120,300)])
        self.t.update(phase='offline',hinted=True)
        self.now+=240
        row = dict(name='demo',pane='new',run='newpid',agent='codex',created=5,state='idle',
                   dead=False,attached=False,_agent_process=(3,1))
        def create(agent,desired,*,candidate,resume):
            self.assertEqual(resume[0]['id'],self.sid)
            self.assertEqual(resume[1],self.codex)
            row['candidate'] = candidate
            return 'demo'
        with (patch.object(server,'list_sessions',return_value=[]),
              patch('topic_recovery.subprocess.run',return_value=type('Lsof',(),dict(returncode=1,stdout='',stderr=''))()),
              patch.object(server,'create_session',side_effect=create) as spawn,
              patch.object(server,'find_session',return_value=row),patch.object(server,'screen',return_value='›'),
              patch.object(recovery,'capture',return_value=self.t['anchor']),
              patch('agent_restart.pane',return_value='%2'),patch.object(server,'deliver_message',return_value=(200,{})) as send):
            self.tick([(1,self.now+600,300)])
            self.tick([])
            self.assertEqual(spawn.call_count,1)
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.args[1]['text'],recovery.CONTINUE)

    def test_new_input_wins_before_due(self):
        self.pi_error()
        self.tick([(100,self.now+100,300)])
        self.bridge.recovery.before_input(self.t,'send')
        self.now+=600
        self.tick([])
        self.assertFalse(self.t.get('quota'))
        self.assertEqual(len(self.calls),1)

    def test_recheck_then_account_change_never_dispatches(self):
        self.codex_error()
        self.tick([(100,self.now+300,300)])
        self.now+=600
        self.tick([(100,self.now+450,300)])
        self.assertEqual(self.t['quota']['reset'],self.now+450)
        self.now+=600
        self.tick([(10,self.now+300,300)],'other')
        self.assertIn('账号',self.bridge.recovery.card(self.t)['note'])
        self.assertFalse(self.t.get('sending'))


class Jobs(unittest.TestCase):
    setUpBase = test_task_runtime.TasksTest.setUpBase
    setUp = test_task_runtime.TasksTest.setUp
    add = test_task_runtime.TasksTest.add

    def test_stop_and_pause_override_a_quota_timer(self):
        import quota_resume as qr
        p = self.add(every=60)
        r = self.q.claim()
        self.assertTrue(self.q.start(r))
        self.q.wait_for_quota(r,[])
        self.now+=3600
        self.assertIsNone(self.q.claim())
        self.q.control(A,p,'pause')
        with patch.object(qr,'read') as reader:
            qr.jobs(self.q,'fixture')
            reader.assert_not_called()
        self.q.control(A,p,'stop')
        self.assertEqual(self.q.list(A)[0]['phase'],'stopped')
        self.assertIsNone(self.q.claim())

    def test_job_email_retry_does_not_recheck_or_repeat_the_occurrence(self):
        import quota_resume as qr
        self.add()
        run = self.q.claim()
        self.q.start(run)
        self.q.wait_for_quota(run,[])
        with (patch.object(qr,'read',return_value=('one',[dict(minutes=300,used=100,reset_at=self.now+120)])) as read,
              patch.object(qr,'notify',side_effect=[OSError('queue down'),None]) as send):
            with self.assertRaises(OSError):
                qr.jobs(self.q,'fixture')
            self.q.recover()
            qr.jobs(self.q,'fixture')
            qr.jobs(self.q,'fixture')
            self.assertEqual(send.call_count,2)
            self.assertEqual(send.call_args_list[0],send.call_args_list[1])
            self.assertEqual(read.call_count,1)
            self.assertIsNone(self.q.claim())

    def test_refused_before_work_can_wait_and_resume_same_run(self):
        import quota_resume as qr
        from task_runtime import Runtime
        p = self.add()
        calls,alerts = [],[]
        def infer(*args,**kwargs):
            calls.append(args[1])
            if len(calls)==1:
                raise qr.Exhausted()
            return dict(text='核验通过')
        def check(used):
            with (patch.object(qr,'read',return_value=('one',[dict(minutes=300,used=used,reset_at=self.now+400)])),
                  patch.object(qr,'notify',side_effect=lambda *a:alerts.append(a))):
                qr.jobs(self.q,'fixture')
        runtime=Runtime(self.q,infer)
        runtime.step();runtime.join()
        check(100)
        row,=self.q.list(A)
        self.assertEqual(row['phase'],'quota')
        self.q.recover()
        runtime.step();runtime.join()
        self.assertEqual(len(calls),1)
        self.now+=600
        check(1)
        runtime.step();runtime.join()
        final,=self.q.list(A)
        self.assertEqual((p,row['run'], 'done'),(final['id'],final['run'],final['phase']))
        self.assertEqual(len(calls),2)
        self.assertEqual(len(alerts),2)
