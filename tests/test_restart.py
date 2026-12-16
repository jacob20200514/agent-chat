"""Global upgrade: only idle verified topics, never re-use another generation."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import server
import telegram_bridge as tg
import agent_restart as ar


class RestartTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(server,'DATA',self.home))
        self.bots = []
        for i in (1,2):
            bot = tg.Bridge(server,Mock(),42,home=self.home,private=i==2)
            bot.client.call.return_value = {'message_id':51}
            bot.state['owner'] = [i,42]
            bot.verified.set()
            bot.ready.set()
            bot.username = 'demo'
            self.bots.append(bot)
            self.addCleanup(bot.stopped.set)
        self.w,self.p = self.bots
        self.pool = tg.Channels(server,self.w)
        self.pool.personal = self.p
        self.batch = self.pool.restarts
        self.enterContext(patch.object(self.batch,'launch'))
        for bot in self.bots:
            bot.state['topics'] = {str(i):dict(phase=phase,rev='r',agent='pi',session='test',
                    run='run',pane='pane',private=bot.private,title='HIDDEN',created=2,
                    anchor=dict(id='private-id',turn='t',state='done')) for i,phase in
                    enumerate(['active','offline','closed','restoring'],1)}

    def request(self,source=None):
        (source or self.w).handle_command(1,dict(text='/restart@demo',message_id=32))
        return server.load(ar.FILE,None)

    def test_only_direct_owner_verified_and_matching(self):
        for extra in [dict(text='/restart all'),dict(forward_origin={}),dict(reply_to_message={'text':'hi'}),
                      dict(text='/restart@else'),dict(quote={})]:
            with self.assertRaises(tg.Refused):
                self.w.handle_command(None,dict({'text':'/restart'},**extra))
        self.p.ready.clear()
        with self.assertRaises(tg.Refused):
            self.request()
        self.p.ready.set()
        self.p.state['owner'][1] = 17
        with self.assertRaises(tg.Refused):
            self.request()
        self.assertFalse((self.home/ar.FILE).exists())

    def test_single_shared_batch_recovery_and_summary_without_private_metadata(self):
        job = self.request(self.p)
        self.assertEqual(len(job['targets']),2)
        self.assertNotIn('HIDDEN',json.dumps(job))
        self.assertEqual(self.request(),job)
        self.assertEqual(self.w.restarts,self.p.restarts)
        self.assertEqual([t['thread'] for t in job['targets']],[1,1])
        with patch.object(ar,'advance',side_effect=[('wait','忙'),('ok','')]) as step:
            self.assertFalse(self.batch.tick(job))
            self.assertEqual(step.call_count,2)
        job = server.load(ar.FILE,None)
        with patch.object(ar,'advance',return_value=('failed','核对失败')) as step:
            self.assertTrue(self.batch.tick(job))
            self.assertEqual(step.call_count,1)
        edits = [c.args[1] for c in self.p.client.call.call_args_list if c.args[0]=='editMessageText']
        self.assertEqual({e['message_id'] for e in edits},{51})
        self.assertIn('失败 1',edits[-1]['text'])
        self.assertIn('成功 1',edits[-1]['text'])
        self.assertNotIn('private-id',str(edits))
        self.assertNotIn('HIDDEN',str(edits))
        self.assertFalse(server.load(ar.FILE,None))

    def test_restart_while_deferred_never_exits_replacement(self):
        job = self.request()
        self.w.topic(1).update(run='new')
        self.p.topic(1).update(rev='new')
        with patch.object(server,'tmux') as tm:
            self.assertTrue(self.batch.tick(job))
            tm.assert_not_called()
        self.assertEqual([t['status'] for t in job['targets']],['skip','skip'])

    def test_busy_attached_compaction_menu_and_unanswered_delivery_all_defer(self):
        target = self.request()['targets'][0]
        row = dict(name='test',attached=0)
        view = dict(session=row,raw='',working=False,reply=None,pi_finals=[])
        with patch.object(server,'tmux') as tm, patch.object(self.w,'observe',return_value=view):
            for change in (dict(working=True),dict(session=dict(row,attached=1)),
                           dict(raw='── ⠋ Auto-compacting\n\n────────────'),
                           dict(raw='────────────\ndraft\n────────────'),
                           dict(raw='Enter to select · Esc to cancel')):
                view.update(change)
                self.assertEqual(ar.advance(self.w,target)[0],'wait')
                view.update(session=row,raw='',working=False)
            self.w.state['inflight']['99'] = dict(message=dict(is_topic_message=True,message_thread_id=1))
            self.assertEqual(ar.advance(self.w,target)[0],'wait')
            tm.assert_not_called()

    def test_unsupported_empty_and_moved_history_are_not_exited(self):
        target = self.request()['targets'][0]
        b = self.w.topic(1)
        with patch.object(server,'tmux') as tm:
            b['agent']='codebuddy'
            self.assertEqual(ar.advance(self.w,target)[0],'skip')
            b['agent']='pi'
            b['anchor']=None
            with patch.object(self.w,'observe',return_value=dict(session={'attached':0},raw='──────────\n\n──────────',working=False)):
                self.assertEqual(ar.advance(self.w,target)[0],'skip')
            tm.assert_not_called()

    def test_busy_reply_and_native_approval_are_not_quit_signals(self):
        target = self.request()['targets'][0]
        t = self.w.topic(1)
        t.update(last_reply='prior',agent='agy',bound_at=0)
        seen = dict(session=dict(attached=0,agy_native=True),raw='',working=False,pi_finals=[])
        with (patch.object(self.w,'observe',return_value=seen),
              patch.object(server,'ask_agy',return_value={'error':'manual'}) as state,
              patch.object(server,'tmux') as tm):
            self.assertEqual(ar.advance(self.w,target),ar.MANUAL)
            state.return_value = {'ready':True}
            seen['pi_finals'] = [(dict(id='new',at=self.w.now_ms(),text='reply'),True)]
            self.assertEqual(ar.advance(self.w,target),ar.BUSY)
            tm.assert_not_called()

    def test_service_restart_with_old_pane_never_reissues_quit(self):
        job = self.request()
        t = self.w.topic(1)
        op = job['targets'][0]['op']
        t.update(phase='restoring',operation=op,rev=op,upgrading=True)
        with (patch.object(server,'list_sessions',return_value=[dict(name='test',run='run',created=2,pane='pane')]),
              patch.object(server,'tmux') as tm,patch.object(server,'create_session') as create):
            self.w.recovery.restore(t,restart=True)
            self.assertEqual(t['phase'],'active')
            self.assertFalse(t['upgrading'])
            self.assertNotEqual(ar.advance(self.w,job['targets'][0])[0],'ok')
            tm.assert_not_called()
            create.assert_not_called()

    def test_resumed_batch_never_exits_completed_generation_or_other_bot(self):
        job = self.request()
        target = job['targets'][0]
        self.w.topic(1).update(run='replacement',rev='new',upgraded=target['op'])
        self.p.topic(1).update(phase='offline')
        self.p.state['owner'] = [123,42]
        with patch.object(server,'tmux') as tm:
            self.assertTrue(self.batch.tick(job))
            self.assertEqual(server.load(ar.FILE,None),job)
            self.p.state['owner'] = [2,42]
            self.assertTrue(self.batch.tick(job))
            self.assertEqual([t['status'] for t in job['targets']],['ok','skip'])
            tm.assert_not_called()

    def test_card_retry_never_restarts_targets(self):
        job = self.request()
        with (patch.object(ar,'advance',side_effect=[('ok',''),tg.Refused('sensitive')]) as step,
              patch.object(self.w,'edit',side_effect=[tg.telegram_api.TelegramError('editMessageText','network'),None]) as edit):
            with self.assertRaises(tg.telegram_api.TelegramError):
                self.batch.tick(job)
            pending = server.load(ar.FILE,None)
            self.assertEqual([t['status'] for t in pending['targets']],['ok','failed'])
            self.assertNotIn('sensitive',str(pending))
            self.assertTrue(self.batch.tick(pending))
            self.assertEqual(step.call_count,2)
            self.assertEqual(edit.call_args_list[0],edit.call_args_list[1])

    def test_reservation_must_persist_before_quit_and_failed_exit_keeps_original(self):
        t = self.w.topic(1)
        t['anchor']['size'] = 99
        target = self.request()['targets'][0]
        with (patch.object(ar,'idle',return_value=None),patch.object(ar,'pane',return_value='%10'),
              patch.object(self.w,'current',return_value={'name':'test'}),
              patch.object(server,'list_sessions',return_value=[]),
              patch.object(ar.recovery,'validate',return_value=(self.home,t['anchor'])),
              patch.object(ar,'quit_agent',side_effect=tg.Refused('guard')) as quit,
              patch.object(self.w.recovery,'restore') as restore):
            self.assertEqual(ar.advance(self.w,target),ar.BUSY)
            with patch.object(server,'save',side_effect=OSError('disk full')),self.assertRaises(tg.Refused):
                ar.advance(self.w,target)
            quit.assert_not_called()
            self.assertEqual(t['rev'],'r')
            with self.assertRaises(tg.Refused):
                ar.advance(self.w,target)
            self.assertEqual(quit.call_count,1)
            restore.assert_not_called()
            self.assertEqual(t['phase'],'active')
            self.assertFalse(t['upgrading'])
            self.assertEqual(t['run'],'run')
            self.assertEqual(t['anchor']['id'],'private-id')

    def test_new_input_retains_binding_during_swap_but_sent_does_not_move(self):
        t = self.w.topic(1)
        pending = dict(message_thread_id=1,is_topic_message=True,_binding=t['rev'])
        sent = dict(pending)
        self.w.state['inflight'].update(a=dict(message=pending),b=dict(message=sent,sending=True))
        self.w.change(t,phase='restoring',rev='op',operation='op',upgrading=True)
        self.assertEqual((pending['_binding'],sent['_binding']),('op','r'))
        self.w.change(t,phase='active',rev='new',operation=None,upgrading=False)
        self.assertEqual((pending['_binding'],sent['_binding']),('new','r'))

    def test_blank_idle_pi_session_restarts_cleanly_as_fresh(self):
        target = self.request()['targets'][0]
        t = self.w.topic(1)
        t.update(agent='pi', anchor=None, switching='old-id', last_reply=None, bound_at=0)
        missing = str(self.home / 'not-yet-created.jsonl')
        row = dict(name='pi-fan', attached=0, run='run')
        view = dict(session=row, raw='──────────\n\n──────────', working=False, reply=None, pi_finals=[])
        with (patch.object(self.w, 'observe', return_value=view),
              patch.object(self.w, 'current', return_value=row),
              patch.object(ar, 'pane', return_value='%9'),
              patch.object(ar.recovery, 'pi_identity', return_value=(missing, 'new-id', str(self.home), 'leaf1', 'idle')),
              patch.object(ar, 'quit_agent') as quit_mock,
              patch.object(self.w.recovery, 'restore') as restore_mock):
            # First pass records quiet proof, second pass upgrades as fresh=True.
            self.assertEqual(ar.advance(self.w, target), ar.BUSY)
            self.assertEqual(ar.advance(self.w, target), ('ok', ''))
            self.assertTrue(t['fresh'])
            quit_mock.assert_called_once_with(self.w, t, row, '%9')
            restore_mock.assert_called_once_with(t)
        # If an on-disk transcript file actually exists without an anchor, keep skipping conservatively.
        existing = self.home / 'exists.jsonl'
        existing.write_text('{}\n')
        t.update(phase='active', anchor=None, fresh=False, upgrading=False, operation=None, rev=target['rev'])
        with patch.object(ar.recovery, 'pi_identity', return_value=(str(existing), 'new-id', str(self.home), 'leaf1', 'idle')):
            self.assertFalse(ar.is_blank_session(self.w, t, row))
