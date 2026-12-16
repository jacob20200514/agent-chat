import concurrent.futures
import threading
from unittest.mock import patch, Mock

import account_handoff as hand
import account_notice
import private_accounts as pa
import quota_resume as qr
import recovery
import server
import telegram_bridge
import test_handoff
from topic_recovery import Refused
import unittest


class Topics(unittest.TestCase):
    setUpBase = test_handoff.Handoff.setUpBase
    probe = test_handoff.Handoff.probe

    def setUp(self):
        test_handoff.Handoff.setUp(self)
        self.enterContext(patch.object(server,'DATA',self.home/'chat'))
        self.b_reset = self.b
        self.b = telegram_bridge.Bridge(server,Mock(),42,home=self.home,private=True,clock=lambda:self.now)
        self.b.verified.set()
        self.b.history.memory.clock = self.m.clock
        self.b.client.call.return_value = {'message_id':42}
        self.item = dict(id='native',size=88,inode=1,leaf='err',state='error',turn='user',dialog=test_handoff.A,
                quota_at=self.now*1000,model_provider='openai-codex',model='gpt-6.3-astra',effort='low',
                quota_model='gpt-6.3-astra',quota_account='A:1')
        self.t = dict(phase='active',private=True,session='pane',run='original',rev='1',agent='pi',pane='1',
                      created=1,title='Private',anchor=dict(self.item,state='open'),last_reply=None)
        self.b.state['topics']['7']=self.t
        self.row = dict(name='pane',run='original',agent='pi',pane='1',created=1,account='A:1',dead=False,
                        state='idle',native_pi=True,private=True,attached=False,_agent_process=(1,1))
        self.enterContext(patch.object(recovery,'capture',return_value=self.item))
        self.enterContext(patch.object(server,'find_session',return_value=self.row))
        self.enterContext(patch.object(server,'screen',return_value=''))
        self.enterContext(patch.object(server,'pi_editor_text',return_value=''))
        self.enterContext(patch.object(recovery,'pi_identity',return_value=('','native','','err','idle')))
        self.enterContext(patch('agent_restart.pane',return_value='%1'))
        self.send = self.enterContext(patch.object(server,'deliver_message',return_value=(200,{})))
        self.enterContext(patch.object(telegram_bridge,'agy_web_url',return_value='https://example.test/'))
        self.notify = self.enterContext(patch.object(qr,'notify',return_value='queued'))
        self.b.recovery.track(self.t,dict(session=self.row,raw='',working=False),'1')
        self.assertEqual(self.t['quota']['target'],'A:1')
        qr.tick(self.b)

    def switch(self):
        card = self.b.recovery.card(self.t)
        return card['id'],next(k for k in card['actions'] if k.startswith('switch:'))

    def test_no_click_original_only_and_one_notification(self):
        rev,action = self.switch()
        account_notice.flush(self.b,self.q)
        account_notice.flush(self.b,self.q)
        self.notify.assert_called_once()
        self.assertIn('8 小时',self.notify.call_args.args[2])
        self.assertIn('https://example.test/#quota',self.notify.call_args.args[2])
        self.readings['B']='available'
        self.now=self.b_reset+6
        qr.tick(self.b)
        self.send.assert_not_called()
        self.readings['A']='available'
        self.now=self.a+6
        qr.tick(self.b)
        qr.tick(self.b)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1]['text'],recovery.CONTINUE)
        self.assertRaises(Refused,self.b.recovery.perform,rev,action)

    def test_two_devices_one_choice_and_delayed_target(self):
        rev,action=self.switch()
        def choose(_):
            try:
                self.b.recovery.perform(rev,action)
                return True
            except Refused:
                return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(choose,range(2))),1)
        self.assertEqual(self.t['quota']['target'],'B:1')
        self.assertEqual(self.t['quota']['reset'],self.b_reset)
        self.send.assert_not_called()
        self.assertEqual(pa.preference(self.m,test_handoff.A),'A:1')
        self.row['attached']=True
        self.readings['B']='available'
        self.now=self.b_reset+5
        qr.tick(self.b)
        self.send.assert_not_called()
        self.assertEqual(self.t['quota']['target'],'B:1')
        self.b.recovery.before_input(self.t,'cancel')
        qr.tick(self.b)
        self.send.assert_not_called()

    def test_read_only_mail_landing_and_stale_job_action(self):
        import private_controls
        pid=self.q.add(test_handoff.A,'event',self.goal)
        run=self.q.claim()
        self.assertTrue(self.q.start(run))
        self.q.wait_for_quota(run,[])
        qr.jobs(self.q,'unused')
        before=self.q.list(test_handoff.A)
        self.b.quota_jobs=self.q
        cards=private_controls.waiting_cards(self.b)
        self.assertEqual(len(cards),2)
        self.assertEqual(before,self.q.list(test_handoff.A))
        job,=[c for c in cards if c['id'].startswith('job:')]
        switch=next(a for a in job['actions'] if a.startswith('switch:'))
        self.assertEqual(self.t['quota']['target'],'A:1')
        result=private_controls.job_action(self.b,job['id'],switch)
        self.assertEqual(result['card']['waiting'],'B')
        self.assertEqual(self.t['quota']['target'],'A:1')
        self.assertRaises(Refused,private_controls.job_action,self.b,job['id'],switch)
        self.assertIn('cancel_timer',result['card']['actions'])
        self.assertRaises(Refused,private_controls.job_action,self.b,job['id'],'cancel_timer')
        private_controls.job_action(self.b,result['card']['id'],'cancel_timer')
        self.assertEqual(self.q.list(test_handoff.A)[0]['phase'],'stopped')
        self.assertEqual(self.t['quota']['target'],'A:1')
        self.send.assert_not_called()

    def test_original_released_while_other_device_has_inflight_choice(self):
        rev,action=self.switch()
        decision=threading.Event()
        finish=threading.Event()
        real=hand.choose
        def delayed(*args):
            pending=real(*args)
            decision.set()
            finish.wait(3)
            return pending
        with patch.object(hand,'choose',delayed),concurrent.futures.ThreadPoolExecutor() as pool:
            result=pool.submit(self.b.recovery.perform,rev,action)
            try:
                self.assertTrue(decision.wait(1))
                self.now=self.a+5
                self.readings['A']='available'
                qr.tick(self.b)
            finally:
                finish.set()
            self.assertRaises(Refused,result.result)
        self.send.assert_called_once()
        self.assertIsNone(self.t['quota'])

    def test_resumed_candidate_reconciles_preference_before_continuing(self):
        rev,action=self.switch()
        self.readings['B']='available'
        self.b.recovery.perform(rev,action)
        # The verified pane binding was persisted, but the process stopped before the preference commit.
        self.row['account']='B:1'
        with patch.object(pa,'remember',side_effect=OSError('disk')):
            with self.assertRaises(Refused):
                self.b.recovery.perform(self.t['rev'],'continue',automatic=self.t['quota'])
        self.send.assert_not_called()
        qr.tick(self.b)
        self.assertEqual(pa.preference(self.m,test_handoff.A),'B:1')
        self.send.assert_called_once()

    def test_unknown_submission_never_gets_a_second_delivery(self):
        self.send.return_value=503,{}
        self.now=self.a+6
        self.readings['A']='available'
        qr.tick(self.b)
        qr.tick(self.b)
        account_notice.flush(self.b,self.q)
        self.send.assert_called_once()
        self.assertIn('未确认',self.notify.call_args.args[-1])
        self.assertEqual(self.t['consumed'],'user')

    def test_new_input_wins_during_click(self):
        rev,action=self.switch()
        choose=hand.choose
        def incoming(*args):
            decision=choose(*args)
            self.b.recovery.before_input(self.t,'send')
            return decision
        with patch.object(hand,'choose',incoming):
            self.assertRaises(Refused,self.b.recovery.perform,rev,action)
        self.assertIsNone(self.t['quota'])
        self.send.assert_not_called()

    def test_background_offer_reconstructed_and_merged_with_foreground(self):
        import private_controls
        pid=self.q.add(test_handoff.A,'event',self.goal)
        run=self.q.claim()
        self.assertTrue(self.q.start(run))
        self.q.wait_for_quota(run,[])
        qr.jobs(self.q,'unused')
        with patch.object(self.b,'say',return_value=8) as say:
            account_notice.flush(self.b,self.q)
            account_notice.flush(self.b,self.q)
            say.assert_called_once()
            self.notify.assert_called_once()
            self.assertIn('涉及 2 项',self.notify.call_args.args[-1])
            button=say.call_args.kwargs['buttons'][0][0]
        self.b.buttons.clear()
        payload=private_controls.job_callback(self.b,7,button['callback_data'])[1]
        self.assertEqual(payload['body']['id'],pid)
        self.assertIsNone(private_controls.job_callback(self.b,8,button['callback_data']))
        private_controls.execute(self.m,test_handoff.A,payload['body'],ui=True)
        self.assertIsNone(private_controls.job_callback(self.b,7,button['callback_data']))
        self.assertEqual(self.t['quota']['target'],'A:1')

    def test_disk_error_does_not_disarm_original(self):
        rev,action=self.switch()
        with patch.object(server,'save',side_effect=OSError('disk')):
            self.assertRaises(Refused,self.b.recovery.perform,rev,action)
        self.assertEqual(self.t['quota']['target'],'A:1')
        self.assertEqual(self.t['quota']['reset'],self.a)
