import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot_channels
import private_actions
import private_health
import private_setup
import telegram_bridge
from private_memory import Memory
import server
import telegram_api
from telegram_bridge import Bridge
from telegram_fake import FakeTelegram, TOKEN


class ChannelsTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        data = patch.object(server, 'DATA', self.home)
        data.start()
        self.addCleanup(data.stop)
        self.no_discovery = patch.object(server, 'list_sessions', return_value=[])

    def bot(self, private, ident, *, topics=True, expected=None):
        tg = FakeTelegram(ident)
        tg.has_topics = topics
        self.addCleanup(tg.close)
        client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=tg.port, secure=False)
        self.addCleanup(client.close)
        b = Bridge(server, client, 42, home=self.home, private=private, expected_id=expected or ident)
        self.addCleanup(b.stopped.set)
        return tg, b

    def test_equal_thread_update_message_and_button_identifiers(self):
        self.no_discovery.start()
        self.addCleanup(self.no_discovery.stop)
        a, b = self.bot(False, 1), self.bot(True, 2)
        for tg, bridge in (a, b):
            poller = threading.Thread(target=bridge.start, daemon=True)
            poller.start()
            self.addCleanup(poller.join, 2)
            self.addCleanup(bridge.stopped.set)
            tg.wait(lambda: tg.sent('setMyCommands'))
            tg.message('/help', thread=320)
            tg.wait(lambda: tg.sent('sendMessage', 320))
        self.assertNotIn('AgentsBot', str(a[0].sent('sendMessage')))
        self.assertIn('AgentsBot', str(b[0].sent('sendMessage')))
        private = b[1]
        self.assertEqual(a[1].state['offset'], private.state['offset'])
        self.assertNotEqual(server.load('telegram-state.json', {})['owner'],
                            server.load('assistant/telegram-state.json', {})['owner'])
        b[0].message('unbound', thread=568)
        b[0].wait(lambda: b[0].sent('sendMessage', 568))
        button = b[0].buttons(b[0].sent('sendMessage', 568)[0])[0]['callback_data']
        a[0].press(button, thread=568)
        a[0].wait(lambda: a[0].sent('answerCallbackQuery'))
        self.assertIn(button, private.buttons)
        self.assertFalse(a[0].sent('createForumTopic'))
        self.assertFalse(b[0].sent('createForumTopic'))
        self.assertNotIn('unbound', json.dumps(a[1].state))

    def test_private_new_numbers_survive_restart_and_concurrent_topics(self):
        from concurrent.futures import ThreadPoolExecutor
        _, bridge = self.bot(True, 2)
        self.assertEqual(bridge.next_private_title(), '助手1号')
        bridge.state['topics']['10'] = dict(title='助手1号', phase='active', rev='a')
        bridge.persist()
        _, restarted = self.bot(True, 2)
        with ThreadPoolExecutor(max_workers=4) as pool:
            names = list(pool.map(lambda _: restarted.next_private_title(), range(5)))
        self.assertCountEqual(names, [f'助手{n}号' for n in range(2, 7)])
        self.assertEqual(server.load('telegram-state.json', {}), {})

    def test_private_new_reuses_smallest_closed_number_only(self):
        _, bridge = self.bot(True, 2)
        bridge.state['private_number'] = 109  # old high-water mark does not reserve numbers
        for i, phase in enumerate(('offline', 'active', 'restoring', 'closing', 'active'), 1):
            bridge.state['topics'][str(i)] = dict(title=f'助手{i}号', phase=phase, rev=str(i))
        bridge.end(2, '已关闭', announce=False)
        bridge.end(5, '已关闭', announce=False)
        _, restarted = self.bot(True, 2)
        self.assertEqual(restarted.next_private_title(), '助手2号')
        self.assertEqual(restarted.next_private_title(), '助手5号')

    def test_failed_start_cleanup_never_closes_a_replacement_or_attached_pane(self):
        name, run, ident = 'assistant-candidate', 'creation-id', '1:222:$3:%4:5'
        server.remember(name, private_run=run)
        for fields in ([ident,run,'1','1','1'], [ident,run,'0','1','2'],
                       [ident,'other','0','1','1'], [ident+'6',run,'0','1','1']):
            with patch.object(server,'tmux',return_value='\t'.join(fields)+'\n') as mux:
                server.discard_private_start(name,run,ident)
                self.assertEqual(mux.call_count, 1)
                self.assertIn(name,server.load('sessions.json',{}))
        with patch.object(server,'tmux',return_value=ident+'\t'+run+'\t0\t1\t1\n') as mux:
            server.discard_private_start(name,run,ident)
            self.assertEqual(mux.call_args.args,('kill-pane','-t','%4'))
            self.assertNotIn(name,server.load('sessions.json',{}))

    def test_private_number_released_if_start_fails(self):
        _, bridge = self.bot(True, 2)
        with patch.object(server, 'create_private', side_effect=RuntimeError('cannot start')) as start:
            with self.assertRaisesRegex(telegram_bridge.Refused, 'cannot start'):
                bridge.new_session('pi', '', None, None)
            start.assert_called_once_with('助手1号')
        self.assertEqual(bridge.next_private_title(), '助手1号')

    def memory_card(self, count=5, long=False):
        tg, bridge = self.bot(True, 2)
        session = dict(name='test', created=1, private=True, pane='pane', run='run1', agent='pi',
                       project='/test', dialog='d' * 24, _agent_process=True, dead=False, state='idle')
        host = patch.object(server, 'find_session', return_value=session)
        host.start()
        self.addCleanup(host.stop)
        bound = bridge.state['topics']['735'] = dict(session='test', rev='rev', created=1, agent='pi',
                                                     pane='pane', run='run1', phase='active')
        (self.home / '.agentsbot').mkdir(mode=0o700)
        memory = private_actions.brain(self.home)
        memory.initialize()
        dialog = session['dialog']
        for i in range(count):
            memory.propose(dialog, 'test', 'USER', f'偏好 <{i}> &' + ('中..' * 290 if long else ''))
        def offer():
            private_actions.telegram(bridge, 735, bound, dict(rev='rev', source=735), pending_only=True)
        offer()
        self.assertEqual(len(tg.sent('sendMessage')), 1)
        msg = tg.next_id
        def click(button, card=None, *, message_id=msg):
            if not card:
                card = (tg.sent('editMessageText') or tg.sent('sendMessage'))[-1]
            token = next(b['callback_data'] for b in tg.buttons(card) if b['text'] == button)
            bridge.handle_callback(735, dict(id='cb', message={'message_id': message_id}, data=token))
            return (tg.sent('editMessageText') or [None])[-1]
        return tg, memory, dialog, offer, click

    def test_unified_private_search_and_verified_quote(self):
        from html import unescape
        from test_unified_search import library
        import history_card
        tg, b = self.bot(True,2)
        (self.home/'.agentsbot').mkdir(mode=0o700)
        b.history.memory.initialize()
        path = library(self.home)
        b.verified.set()
        b.handle_command(None,dict(text='/search 青竹'))
        sent = tg.sent('sendMessage')[-1]
        self.assertIn('经验库',sent['text'])
        self.assertIn('demo.md',sent['text'])
        reply = dict(reply_to_message=dict(message_id=tg.next_id,text=unescape(sent['text'])))
        self.assertIn('经验库',history_card.quoted(b,reply,None))
        path.unlink()
        with self.assertRaises(history_card.Refused):
            history_card.quoted(b,reply,None)
        with self.assertRaises(history_card.Refused):
            b.handle_command(None,dict(text='/kb 青竹',forward_origin={}))

    def test_tasks_button_is_revision_bound_and_cannot_transfer_approval(self):
        import private_controls
        from test_private_history import A,B,archive
        from private_skills import Skills
        tg,b = self.bot(True,2)
        (self.home/'.agentsbot').mkdir(mode=0o700)
        m = b.history.memory
        m.initialize()
        archive(m,A,'本话题青竹')
        Skills(m).initialize()
        b.verified.set()
        bound = b.state['topics']['12'] = dict(rev='rev',anchor=dict(dialog=A),phase='offline')
        m.propose(A,'fixture','MEMORY','待批准')
        m.propose(B,'fixture','MEMORY','另一话题')
        private_controls.menu(b,12,A)
        sent = tg.sent('sendMessage')[-1]
        self.assertNotIn('另一话题',sent['text'])
        callback = next(x['callback_data'] for x in tg.buttons(sent) if '批准' in x['text'])
        ident = tg.next_id
        b.handle_callback(12,dict(data=callback,id='fixture',message=dict(message_id=ident)))
        self.assertEqual(tg.sent('editMessageText')[-1]['message_id'],ident)
        self.assertIn('待批准',m.select(A,''))
        self.assertNotIn('待批准',m.select(B,''))
        self.assertEqual(len(m.preview(B)['pending']),1)
        self.assertEqual(len(tg.sent('sendMessage')),1)

    def test_offline_skills_bound_to_one_private_card(self):
        from test_private_history import archive,A
        from private_skills import Skills
        tg,b = self.bot(True,2)
        (self.home/'.agentsbot').mkdir(mode=0o700)
        m = b.history.memory
        m.initialize()
        archive(m,A,'青竹 <原稿>', '按时间整理')
        Skills(m).initialize()
        b.verified.set()
        b.handle_command(None,dict(text='/skills'))
        sent = tg.sent('sendMessage')[0]
        ident = tg.next_id
        self.assertIn('私人技能',sent['text'])
        callback = next(x['callback_data'] for x in tg.buttons(sent) if '发现' in x['text'])
        b.handle_callback(None,dict(data=callback,id='fixture',message=dict(message_id=ident)))
        card = tg.sent('editMessageText')[-1]
        self.assertIn('青竹',card['text'])
        self.assertNotIn('<原稿>',card['text'])
        self.assertEqual(ident,card['message_id'])
        self.assertEqual(len(tg.sent('sendMessage')),1)
        self.assertRaises(telegram_bridge.Refused,b.handle_command,None,dict(text='/skills',forward_origin={}))

    def test_search_card_quote_revisions_and_offline_main(self):
        from html import unescape
        from test_private_history import archive, A
        tg, b = self.bot(True,2)
        (self.home/'.agentsbot').mkdir(mode=0o700)
        m = b.history.memory
        m.initialize()
        archive(m,A,'青竹 <旧>', '青竹 中间', '青竹 新决定')
        b.verified.set()
        b.handle_command(None, {'text':'/history 青竹'})
        self.assertEqual(1,len(tg.sent('sendMessage')))
        sent = tg.sent('sendMessage')[0]
        ident = tg.next_id
        self.assertIn('新决定',sent['text'])
        original = dict(reply_to_message=dict(message_id=ident,text=unescape(sent['text'])),
                        quote=dict(text='新决定'),text='复述')
        import history_card
        quote = history_card.quoted(b,original,None)
        self.assertIn('我说',quote)
        self.assertNotIn('青竹',quote)
        def click(label,card):
            token = next(x['callback_data'] for x in tg.buttons(card) if x['text']==label)
            b.handle_callback(None,dict(data=token,id='fixture',message=dict(message_id=ident)))
        click('下一条',sent)
        page=tg.sent('editMessageText')[-1]
        self.assertIn('助手说',page['text'])
        self.assertEqual(1,len(tg.sent('sendMessage')))
        with self.assertRaises(telegram_bridge.Refused):
            history_card.quoted(b,original,None)
        click('仅看我说的',page)
        self.assertIn('我说',tg.sent('editMessageText')[-1]['text'])
        archive(m,A,'新分支')
        with self.assertRaises(telegram_bridge.Refused):
            history_card.quoted(b,original,None)
        with self.assertRaises(telegram_bridge.Refused):
            b.handle_command(None,dict(text='/history 青',forward_origin={}))
        self.assertFalse(tg.sent('createForumTopic'))

    def test_one_card_batch_approval_and_undo_preview(self):
        tg, memory, dialog, offer, click = self.memory_card()
        original = tg.sent('sendMessage')[0]
        self.assertIn('偏好 &lt;4&gt; &amp;', original['text'])
        offer()
        memory.propose(dialog, 'test', 'USER', 'not in card')
        saved = click('全部批准')
        self.assertIn('已保存 5 条', saved['text'])
        self.assertEqual(len(memory.preview(dialog)['active']), 6)
        self.assertEqual([p['text'] for p in memory.preview(dialog)['pending']], ['not in card'])
        click('全部批准', original)
        click('全部拒绝', original)
        self.assertEqual(len(tg.sent('editMessageText')), 1)
        undo = click('预览撤销')
        self.assertIn('遗忘', undo['text'])
        self.assertEqual(len(memory.preview(dialog)['active']), 6)
        self.assertIn('已撤销 5 条', click('全部批准')['text'])
        self.assertEqual(len(memory.preview(dialog)['active']), 1)
        self.assertEqual(len(tg.sent('sendMessage')), 1)
        self.assertEqual({m['message_id'] for m in tg.sent('editMessageText')}, {1001})
        offer()
        self.assertEqual(len(tg.sent('sendMessage')), 2)
        self.assertIn('not in card', tg.sent('sendMessage')[-1]['text'])

    def test_individual_choices_survive_page_turns_without_approving_anything_else(self):
        tg, memory, dialog, offer, click = self.memory_card(5, long=True)
        original = tg.sent('sendMessage')[0]
        page = click('下一页')
        self.assertNotEqual(original['text'], page['text'])
        self.assertIn('偏好 &lt;4&gt;', page['text'])
        self.assertNotIn('偏好 &lt;4&gt;', original['text'])
        click('上一页')
        click('逐条选择')
        click('全部批准', original)
        self.assertEqual(len(memory.preview(dialog)['pending']), 5)
        click('批准 1')
        click('拒绝 2')
        self.assertEqual(len(memory.preview(dialog)['active']), 2)
        self.assertEqual(len(memory.preview(dialog)['pending']), 3)
        click('返回汇总')
        click('全部拒绝')
        self.assertEqual(len(memory.preview(dialog)['active']), 2)
        self.assertFalse(memory.preview(dialog)['pending'])
        self.assertEqual(len(tg.sent('sendMessage')), 1)
        self.assertTrue(all(len(m['text']) < 4096 for m in tg.sent('editMessageText')))

    def test_web_edits_invalidate_approval_without_discarding_other_choices(self):
        tg, memory, dialog, offer, click = self.memory_card(2)
        second = memory.preview(dialog)['pending'][1]
        memory.decide(dialog, 'edit', second['id'], second['digest'], 'changed')
        card = click('全部批准')
        self.assertEqual(len(memory.preview(dialog)['active']), 1)
        self.assertEqual(len(memory.preview(dialog)['pending']), 2)
        self.assertNotIn('changed', card['text'])
        self.assertIn('已处理', card['text'])
        offer()
        self.assertIn('changed', tg.sent('sendMessage')[-1]['text'])
        self.assertNotIn('偏好', tg.sent('sendMessage')[-1]['text'])

    def test_card_wrong_message_and_delivery_error_after_commit(self):
        tg, memory, dialog, offer, click = self.memory_card()
        click('全部拒绝', message_id=88)
        self.assertEqual(len(memory.preview(dialog)['pending']), 5)
        tg.fail['editMessageText'] = [(400, 'message to edit not found')]
        click('全部批准')
        self.assertEqual(len(memory.preview(dialog)['active']), 6)
        self.assertEqual(len(tg.sent('sendMessage')), 2)
        self.assertIn('已保存 5 条', tg.sent('sendMessage')[-1]['text'])
        self.assertIn('/memory', tg.sent('sendMessage')[-1]['text'])

    def test_wrong_credentials_disabled_before_replay(self):
        server.save('assistant/telegram-state.json', {'owner': [2,42], 'offset': 80, 'inflight': {'1': {}}})
        for params in [dict(ident=1), dict(ident=2, expected=4), dict(ident=2, topics=False)]:
            tg, b = self.bot(True, **params)
            b.start()
            self.assertFalse(b.verified.is_set())
            self.assertFalse(tg.sent('getUpdates') or tg.sent('deleteMessage') or tg.sent('sendMessage'))
            self.assertEqual(server.load('assistant/telegram-state.json', {})['offset'], 80)

    def test_discovery_fences_wrong_role_and_marked_unattested_panes(self):
        rows = [{'name':'first', 'private':True}, {'name':'second'}]
        host = SimpleNamespace(list_sessions=lambda: rows, find_session=lambda n: rows[0])
        work = bot_channels.ScopedHost(host, False)
        self.assertEqual(work.list_sessions(), [rows[1]])
        with self.assertRaises(KeyError):
            work.find_session('first')
        pane = 'fake\t1\t0\tpi\t/dev/ttys099\t1\t1\t0\t4\t5000\tserver:pane\t|private\n'
        with patch.object(server, 'tmux', return_value=pane), patch.object(server, 'detect_agent', return_value='pi'):
            self.assertEqual(server.list_sessions(), [])

    def test_user_setup_writes_no_credential_and_never_polls(self):
        self.check_setup(existing=True)

    def test_first_setup_unlocks_then_creates_and_verifies(self):
        self.check_setup(existing=False)

    def check_setup(self, *, existing):
        server.save('telegram.json', {'allowed_user_id': 42})
        fake = FakeTelegram(54321)
        self.addCleanup(fake.close)
        client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=fake.port, secure=False)
        assistant = '54321:' + 'x' * 32
        reads = [assistant, TOKEN] if existing else [None, None, TOKEN, assistant]
        with (patch.object(Path, 'home', return_value=self.home),
              patch.object(private_setup.os, 'umask'), patch('builtins.print'),
              patch.object(sys.stdin, 'isatty', return_value=True),
              patch.object(sys.stdout, 'isatty', return_value=True),
              patch.object(telegram_bridge, 'load_token', side_effect=reads),
              patch.object(telegram_api, 'Client', return_value=client),
              patch.object(private_setup.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as command):
            private_setup.configure()
            self.assertEqual([c.args[0][1] for c in command.call_args_list],
                             [] if existing else ['unlock-keychain', 'add-generic-password'])
            self.assertNotIn(assistant, str(command.call_args_list))
        self.assertEqual(server.load('assistant/telegram.json', {}), {'allowed_user_id':42, 'bot_id':54321})
        self.assertFalse(fake.sent('getUpdates') or fake.sent('sendMessage'))
        self.assertTrue(fake.sent('getMe'))
        with private_actions.brain(self.home).locked() as db:
            self.assertEqual(db['format'],2)
        for path in self.home.rglob('*'):
            if path.is_file():
                self.assertNotIn(assistant.encode(), path.read_bytes())

    def test_assistant_setup_unlocks_before_prompt_and_rechecks(self):
        server.save('telegram.json', {'allowed_user_id': 42})
        login = str(self.home / 'Library/Keychains/login.keychain-db')
        unlock = ['/usr/bin/security', 'unlock-keychain', login]
        create = ['/usr/bin/security', 'add-generic-password', '-s', 'agentsbot-telegram', '-a', 'bot', '-w']
        for label, reads, responses, commands, reason in [
                ('locked', [None], [1], [unlock], '解锁'),
                ('already stored', [None, TOKEN, TOKEN], [0], [unlock], '独立令牌'),
                ('interaction denied', [None, None, TOKEN], [0, 36], [unlock, create], '钥匙串写入失败')]:
            with (self.subTest(label=label), patch.object(Path, 'home', return_value=self.home),
                  patch.object(private_setup.os, 'umask'), patch.object(sys.stdin, 'isatty', return_value=True),
                  patch.object(sys.stdout, 'isatty', return_value=True), patch('builtins.print'),
                  patch.object(telegram_bridge, 'load_token', side_effect=reads),
                  patch.object(private_setup.subprocess, 'run', side_effect=[
                      SimpleNamespace(returncode=code) for code in responses]) as command):
                with self.assertRaisesRegex(SystemExit, reason):
                    private_setup.configure()
                self.assertEqual([call.args[0] for call in command.call_args_list], commands)
                self.assertFalse(server.load('assistant/telegram.json', None))

    def test_duplicate_token_cannot_start_a_second_poller(self):
        server.save('telegram.json', {'allowed_user_id':42})
        server.save('assistant/telegram.json', {'allowed_user_id':42, 'bot_id':12345})
        seen = []
        ready = threading.Event()

        def token(*args):
            seen.append(bool(args))
            if args:
                ready.set()
            return '12345:' + 'z' * 32

        with (patch.object(telegram_bridge, 'load_token', side_effect=token),
              patch.object(Bridge, 'start', autospec=True) as start):
            hub = telegram_bridge.start(server)
            self.assertTrue(ready.wait(2))
            from time import monotonic, sleep
            deadline = monotonic() + 2
            while not server.load('assistant/telegram-status.json', None) and monotonic() < deadline:
                sleep(.01)
            self.assertFalse(server.load('assistant/telegram-status.json', {})['enabled'])
            self.assertIsNone(hub.personal)
            self.assertEqual(seen, [False, True])
            start.assert_called_once_with(hub.work)

    def test_skill_health_requires_verified_recovery(self):
        from private_skills import Skills
        (self.home/'.agentsbot').mkdir(mode=0o700)
        tg,b = self.bot(True,2)
        m = b.history.memory
        m.initialize()
        s = Skills(m)
        s.initialize()
        now = 100
        b.clock = lambda:now
        events = []
        def notify(event, phase, elapsed):
            events.append((phase,event['key'],elapsed))
        s.path.rename(s.root/'held')
        for now in (100,160,190):
            private_health.inspect(b,notify)
        self.assertFalse(s.path.exists())
        (s.root/'held').rename(s.path)
        now = 200
        private_health.inspect(b,notify)
        self.assertEqual(events,[('down','skills',60),('ok','skills',100)])

    def test_health_one_alert_one_recovery_and_no_private_body(self):
        (self.home / '.agentsbot').mkdir(mode=0o700)
        memory = Memory(self.home / '.agentsbot/brain')
        memory.initialize()
        now = 600
        bridge = SimpleNamespace(state={}, lock=threading.RLock(), persist=lambda: None,
                                 clock=lambda: now, home=self.home)
        events = []
        def notify(event, phase, elapsed):
            events.append((phase, event['code'], elapsed))
        memory.index.rename(memory.root / 'offline')
        for now in (600, 630, 660, 690):
            private_health.inspect(bridge, notify)
        (memory.root / 'offline').rename(memory.index)
        for now in (720, 750):
            private_health.inspect(bridge, notify)
        self.assertEqual(events, [('down','FileNotFoundError',60), ('ok','FileNotFoundError',120)])
