"""Conversation lifetime is independent of a Telegram thread and tmux process."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import reply_status
import server
import telegram_bridge
import test_recovery
from topic_recovery import Refused


class Conversations(unittest.TestCase):
    setUp = test_recovery.HistoryTest.setUp
    append = staticmethod(test_recovery.HistoryTest.append)

    def finish(self):
        self.append(self.pi, dict(id='fin', parentId='old', type='message', timestamp='2026-12-13T00:00:00Z',
            message=dict(role='assistant', stopReason='stop', model='gpt-6.3-astra', provider='openai-codex',
                         content=[dict(type='text',text='旅程甲 <img>')])))
        cursor = reply_status.reply_status(f'pi:{self.pi}',('fin',None))['id']
        self.t.update(phase='closing', agent='pi', last_reply=cursor, bound_at=1, hinted=True,
                      anchor=test_recovery.recovery.record(self.home,'pi',self.pi))

    def close(self):
        with patch.object(self.bridge,'drop_topic',return_value=True):
            self.bridge.finish_close(7,self.t,killed=True)
        self.assertTrue(self.t['closed'])

    def test_archive_survives_restart_no_body_in_store_and_only_once(self):
        self.finish()
        self.close()
        b = telegram_bridge.Bridge(server,None,42,home=self.home)
        b.conversations.load_legacy()
        records = b.conversations.cards()
        self.assertEqual(len(records),1)
        self.assertIn('旅程甲',records[0]['preview'])
        self.assertNotIn('旅程甲',json.dumps(b.state,ensure_ascii=False))
        self.assertNotIn(self.sid,json.dumps(records))
        self.assertNotIn(str(self.home),json.dumps(records))
        def open_one(_):
            try:
                return b.recovery.perform(records[0]['id'],'reopen')
            except Refused:
                return None
        with (patch.object(b,'create_topic',return_value=10) as create,
              patch.object(b.recovery,'restore',side_effect=Refused('fixture stop')),
              patch.object(b,'notice'),ThreadPoolExecutor(max_workers=2) as pool):
            list(pool.map(open_one,range(2)))
        create.assert_called_once()
        self.assertFalse(b.conversations.cards())
        self.assertEqual(b.topic(10)['anchor']['id'],self.sid)
        self.assertEqual(b.topic(10)['last_reply'],self.t['last_reply'])
        self.assertTrue(b.topic(10)['bound_at']>self.t['bound_at'])
        self.assertEqual(b.topic(10)['phase'],'restoring')
        with patch.object(server,'list_sessions',return_value=[]):
            b.adopt()
        b = telegram_bridge.Bridge(server,None,42,home=self.home)
        b.conversations.load_legacy()
        self.assertFalse(b.conversations.cards())

    def test_bad_source_or_create_failure_does_not_consume_archive(self):
        self.finish()
        self.close()
        b=self.bridge
        key=b.conversations.cards()[0]['id']
        with patch.object(b,'create_topic',side_effect=Refused('no topic')) as create:
            with self.assertRaisesRegex(Refused,'no topic'):
                b.recovery.perform(key,'reopen')
            self.assertEqual(key,b.conversations.cards()[0]['id'])
            self.pi.rename(self.pi.with_suffix('.gone'))
            with self.assertRaises(Refused):
                b.recovery.perform(key,'reopen')
            create.assert_called_once()
        self.assertNotIn('旅程甲',str(b.conversations.cards()))

    def test_close_not_committed_never_deletes_or_publishes(self):
        self.finish()
        with (patch.object(self.bridge,'drop_topic') as drop,patch.object(server,'save',side_effect=OSError('disk'))):
            with self.assertRaises(Refused):
                self.bridge.finish_close(7,self.t,killed=True)
            drop.assert_not_called()
        self.assertFalse(self.bridge.conversations.cards())
        self.assertEqual(self.t['phase'],'closing')
        self.close()
        self.assertEqual(len(self.bridge.conversations.cards()),1)

    def test_legacy_exact_hash_not_filename_or_title_and_never_cross_channel(self):
        self.finish()
        self.t.update(phase='closed',closed=True,ended='已关闭',anchor=None)
        b=self.bridge
        b.state['topics']['8']=dict(self.t,rev='second',last_reply='e'*24)
        before=json.dumps(b.state)
        b.conversations.load_legacy()
        self.assertEqual(json.dumps(b.state),before)
        self.assertEqual(len(b.conversations.cards()),1)
        self.assertIn('旅程甲',b.conversations.cards()[0]['preview'])
        self.assertEqual(b.conversations.entries()['rev1']['anchor'].get('model'),'gpt-6.3-astra')
        private=telegram_bridge.Bridge(server,None,42,home=self.home,private=True)
        private.state['topics']['5']=dict(self.t,private=True)
        private.conversations.load_legacy()
        self.assertFalse(private.conversations.cards())
        self.append(self.pi,dict(id='another',parentId='old',type='message',message=dict(role='user')))
        b.conversations.load_legacy()
        self.assertFalse(b.conversations.cards())

    def test_legacy_codex_final_matches_only_this_turn(self):
        self.append(self.codex,dict(type='turn_context',payload=dict(model='gpt-6.3-astra',effort='xhigh')),
                    dict(type='response_item',payload=dict(type='message',phase='final_answer',
                    role='assistant',content=[dict(type='output_text',text='旅行乙')])),
                    dict(type='event_msg',timestamp='2026-12-13T01:00:00Z',payload=dict(type='task_complete',
                    turn_id='a',last_agent_message='旅行乙')))
        cursor=reply_status.reply_status('codex:'+self.sid,('a',None))['id']
        self.t.update(phase='closed',closed=True,ended='已关闭',anchor=None,last_reply=cursor,bound_at=1)
        self.bridge.conversations.load_legacy()
        self.assertEqual(len(self.bridge.conversations.cards()),1)
        self.assertIn('旅行乙',self.bridge.conversations.cards()[0]['preview'])
        self.assertEqual(self.bridge.conversations.entries()['rev1']['anchor'].get('effort'),'xhigh')

    def test_web_close_before_topic_adoption_saves_exact_history(self):
        self.finish()
        self.bridge.state['topics'].clear()
        row=dict(agent='pi',name='new-web',created=6,nickname='新问题',agent_label='Pi',pane='p',run='r',
                 _agent_process=(2,3),dead=False,state='idle')
        with (patch.object(server,'close_session') as kill,
              patch.object(server,'screen',return_value='screen'),
              patch.object(server,'find_session',return_value=row),
              patch.object(test_recovery.recovery,'capture',return_value=self.t['anchor'])):
            self.bridge.close_web(row,None)
        kill.assert_called_once_with('new-web')
        self.assertEqual(self.bridge.archives()[0]['title'],'Pi · 新问题')
        self.assertEqual(len(self.bridge.state['topics']),0)

    def test_sessions_search_pages_and_stale_buttons(self):
        b=self.bridge
        self.finish()
        self.close()
        item=next(iter(b.conversations.entries().values()))
        b.state['archives'].update({str(i):dict(item,title='游记'+str(i)) for i in range(7)})
        with patch.object(b,'say') as say,patch.object(server,'list_sessions',return_value=[]):
            b.conversations.show(None,None,'游记')
            self.assertIn('1/2',say.call_args.args[1])
            self.assertNotIn('Fixture',say.call_args.args[1])
            self.assertNotIn('<img>',say.call_args.args[1])
            self.assertEqual(say.call_args.kwargs['buttons'][-1][0]['text'],'下一页')
            b.conversations.show(None,None,'游记',1)
            self.assertIn('2/2',say.call_args.args[1])
            self.assertEqual(say.call_args.kwargs['buttons'][-1][0]['text'],'上一页')
            with self.assertRaises(Refused):
                b.conversations.select(dict(action='locate',target=7,stamp='old'))

    def test_late_observation_after_exit_does_not_poison_verified_anchor(self):
        self.finish()
        self.t.update(phase='active')
        seen=dict(raw='',session=dict(agent='pi',name='demo',_agent_process=(22,1)))
        with patch.object(server,'tmux',return_value=''),patch.object(server,'list_sessions',return_value=[]):
            self.bridge.recovery.track(self.t,seen,self.t['rev'])
        self.assertFalse(self.t.get('unverified'))

    def test_only_pending_messages_for_same_topic_follow_reconnect(self):
        self.finish()
        self.t.update(phase='active',rev='original')
        b=self.bridge
        msg=dict(message_thread_id=7,is_topic_message=True,message_id=31,_binding='original',text='new')
        older=dict(msg,message_id=30,_binding='stale')
        b.state['inflight']={'31':dict(message=msg),'30':dict(message=older)}
        with patch.object(b.recovery,'show'):
            b.disconnected(7,self.t)
            b.disconnected(7,self.t)
        self.assertEqual(self.t['phase'],'offline')
        self.assertEqual(msg['_binding'],self.t['rev'])
        self.assertEqual(older['_binding'],'stale')
        old=msg['_binding']
        b.change(self.t,phase='restoring',fresh=True,rev='different')
        self.assertEqual(msg['_binding'],old)
