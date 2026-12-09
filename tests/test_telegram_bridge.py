"""The Telegram bridge end to end: a fake Bot API over HTTP, real tmux (its own socket), the real server functions
(create_session, deliver_message, session locks, reply records) and a fake Claude CLI in the pane."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import server
import telegram_api
import telegram_bridge
from telegram_fake import TOKEN, FakeTelegram

TESTS = Path(__file__).resolve().parent
REAL_TMUX = shutil.which('tmux') or '/opt/homebrew/bin/tmux'
FFMPEG = shutil.which('ffmpeg') or '/opt/homebrew/bin/ffmpeg'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64


@unittest.skipUnless(os.path.exists(REAL_TMUX) and shutil.which('zsh'), 'needs tmux and zsh')
class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='agentchat-tg-')
        cls.root = Path(cls.tmp.name).resolve()
        bin_dir = cls.root / 'bin'
        bin_dir.mkdir()
        cls.socket = 'agentchat-tg-test-%d' % os.getpid()
        tmux = bin_dir / 'tmux'
        tmux.write_text('#!/bin/sh\nexec %s -L %s "$@"\n' % (REAL_TMUX, cls.socket))
        tmux.chmod(0o755)
        (bin_dir / 'claude').symlink_to(os.path.realpath(sys.executable))
        (cls.root / 'zdot').mkdir()
        (cls.root / 'zdot' / '.zshrc').write_text('')
        cls.home = cls.root / 'home'
        cls.home.mkdir()
        cls.saved = {'env': {k: os.environ.get(k) for k in ('ZDOTDIR', 'FAKE_HOME', 'FAKE_WORK')},
                     'TMUX': server.TMUX, 'command': server.AGENTS['claude']['command'],
                     'DATA': server.DATA, 'UPLOADS': server.UPLOADS}
        os.environ.update(ZDOTDIR=str(cls.root / 'zdot'), FAKE_HOME=str(cls.home), FAKE_WORK='4')
        server.TMUX = str(tmux)
        server.AGENTS['claude']['command'] = '%s %s' % (bin_dir / 'claude', TESTS / 'fake_agent.py')

    @classmethod
    def tearDownClass(cls):
        subprocess.run([REAL_TMUX, '-L', cls.socket, 'kill-server'], capture_output=True)
        for key, value in cls.saved['env'].items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        server.TMUX = cls.saved['TMUX']
        server.AGENTS['claude']['command'] = cls.saved['command']
        server.DATA, server.UPLOADS = cls.saved['DATA'], cls.saved['UPLOADS']
        cls.tmp.cleanup()

    def setUp(self):
        subprocess.run([REAL_TMUX, '-L', self.socket, 'kill-server'], capture_output=True)
        self.data = Path(tempfile.mkdtemp(dir=self.root))
        server.DATA, server.UPLOADS = self.data, self.data / 'uploads'
        server.seen_messages.clear()
        self.fake = FakeTelegram()
        self.addCleanup(self.fake.close)
        self.bridge = self.start_bridge()

    def start_bridge(self, **kwargs):
        client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=self.fake.port, secure=False)
        bridge = telegram_bridge.Bridge(server, client, 42, home=self.home, **kwargs)
        self.addCleanup(client.close)
        threading.Thread(target=bridge.start, daemon=True).start()
        self.addCleanup(bridge.stopped.set)
        self.fake.wait(lambda: self.fake.sent('setMyCommands'), what='startup')
        return bridge

    # ---- helpers ----

    def texts(self, thread=None):
        return [p['text'] for p in self.fake.sent('sendMessage', thread)]

    def wait_text(self, needle, thread=None, timeout=20):
        return self.fake.wait(lambda: next((t for t in self.texts(thread) if needle in t), None), timeout, repr(needle))

    def button(self, label, thread=None):
        def find():
            for params in reversed(self.fake.sent('sendMessage', thread) + self.fake.sent('editMessageText')):
                for b in self.fake.buttons(params):
                    if b['text'] == label:
                        return b['callback_data']
            return None
        return self.fake.wait(find, what='button ' + label)

    def new_topic(self, nickname=''):
        """Safe to call more than once in a test: it waits for this /new's prompt, topic and greeting."""
        asks, made = len(self.fake.sent('sendMessage', 0)), len(self.fake.sent('createForumTopic'))
        bound = {p['message_thread_id'] for p in self.fake.sent('sendMessage') if p.get('message_thread_id') and '已连接' in p['text']}
        self.fake.message('/new ' + nickname if nickname else '/new')
        prompt = self.fake.wait(lambda: next((p for p in self.fake.sent('sendMessage', 0)[asks:] if self.fake.buttons(p)), None), what='prompt')
        self.fake.press(next(b['callback_data'] for b in self.fake.buttons(prompt) if b['text'] == 'Claude'))
        topic = self.fake.wait(lambda: self.fake.sent('createForumTopic')[made:], what='topic')[-1]
        thread = self.fake.wait(lambda: next((p['message_thread_id'] for p in self.fake.sent('sendMessage')
                                              if p.get('message_thread_id') and '已连接' in p['text']
                                              and p['message_thread_id'] not in bound), None), what='bound')
        self.assertTrue(topic['name'].startswith('Claude · '))
        return thread

    def session_of(self, thread):
        return self.bridge.topic(thread)['session']

    # ---- tests ----

    def test_new_session_chat_reply_progress_and_hint(self):
        thread = self.new_topic('tg-a')
        self.assertEqual(self.session_of(thread), 'tg-a')
        self.fake.message('你好 **世界**', thread=thread)
        reply = self.wait_text('ECHO:', thread)
        self.assertIn(telegram_bridge.HINT, reply.replace('&lt;', '<').replace('&gt;', '>'))
        self.assertIn('你好 <b>世界</b>', reply)
        progress = [p for p in self.fake.sent('sendMessage', thread) if p['text'].startswith('⏳')]
        self.assertEqual(len(progress), 1)
        self.fake.wait(lambda: self.fake.sent('deleteMessage'), what='progress removed')
        self.assertTrue(self.fake.sent('setMessageReaction'))
        # Later messages go without the hint; two quick ones become one prompt.
        self.fake.message('第一句', thread=thread)
        self.fake.message('第二句', thread=thread)
        second = self.wait_text('第一句', thread)
        self.assertIn('第一句\n\n第二句', second)
        self.assertNotIn('来自 Telegram', second)
        self.assertEqual(sum('ECHO:' in t for t in self.texts(thread)), 2)

    def test_only_the_allowed_user_in_a_private_chat(self):
        self.fake.message('/new', user=7)
        self.fake.message('/new', chat=-100123)
        time.sleep(2.5)
        self.assertEqual(self.fake.sent('sendMessage'), [])
        self.assertEqual(self.bridge.ignored, 2)

    def test_menu_buttons_press_keys(self):
        thread = self.new_topic('tg-menu')
        self.fake.message('MENU', thread=thread)
        self.wait_text('Agent 在等你选', thread)
        self.fake.press(self.button('1', thread), thread=thread)
        self.wait_text('menu chose 1', thread)
        self.fake.wait(lambda: any('菜单已处理' in p['text'] for p in self.fake.sent('editMessageText')), what='menu closed')

    def test_usage_limit_footer_is_no_menu(self):
        # 2026-12-06: Claude out of usage keeps "Continuing automatically at ... · Esc to cancel" under its input
        # box. That was taken for a menu: digit buttons typed "222" into the box and messages were refused.
        thread = self.new_topic('tg-limit')
        self.fake.message('LIMIT', thread=thread)
        self.wait_text("hit your weekly limit", thread)
        time.sleep(telegram_bridge.WATCH_SECONDS * 2 + 0.5)
        self.assertFalse([t for t in self.texts(thread) if 'Agent 在等你选' in t])
        self.fake.message('still there?', thread=thread)
        self.wait_text('ECHO: still there?', thread)

    def test_answered_limit_menu_is_closed(self):
        # The same day: 2 in Claude's usage-limit menu did pick "continue automatically", but the menu message
        # kept its buttons (the screen after it was taken for a menu) and the next taps typed 2s into the box.
        thread = self.new_topic('tg-limit-menu')
        self.fake.message('LIMITMENU', thread=thread)
        self.wait_text('Agent 在等你选', thread)
        self.fake.press(self.button('2', thread), thread=thread)
        self.fake.wait(lambda: any('菜单已处理' in p['text'] for p in self.fake.sent('editMessageText')), what='menu closed')
        box = [line for line in server.clean(server.screen('tg-limit-menu')).split('\n') if line.startswith('❯')][-1]
        self.assertEqual(box.strip(), '❯')

    def test_closed_session_ends_the_topic(self):
        thread = self.new_topic('tg-gone')
        subprocess.run([REAL_TMUX, '-L', self.socket, 'kill-session', '-t', '=tg-gone'], check=True)
        # Closed elsewhere: the topic is deleted, as /close does.
        self.fake.wait(lambda: [p for p in self.fake.sent('deleteForumTopic') if p['message_thread_id'] == thread], what='deleted')
        self.assertTrue(self.bridge.topic(thread)['closed'])
        time.sleep(2.5)
        self.assertEqual(len(self.fake.sent('deleteForumTopic')), 1)
        # Where Telegram would not delete it, it says the session ended.
        other = self.new_topic('tg-gone2')
        self.fake.fail['deleteForumTopic'] = [(400, 'Bad Request: not enough rights')]
        subprocess.run([REAL_TMUX, '-L', self.socket, 'kill-session', '-t', '=tg-gone2'], check=True)
        self.wait_text('会话已结束', other)
        self.fake.message('还在吗', thread=other)
        self.wait_text('这个话题的会话已结束', other)

    def test_never_types_into_a_shell(self):
        name = server.create_session(server.SHELL_ONLY, 'tg-shell')
        created = server.find_session(name)['created']
        bridge = self.bridge
        bridge.clock = lambda: created + telegram_bridge.STARTING_SECONDS + 5
        bridge.bind(900, name, created, 'claude', 'Claude · tg-shell')
        marker = self.root / 'pwned'
        self.fake.message('touch %s' % marker, thread=900)
        self.wait_text('已结束', 900)
        time.sleep(1)
        self.assertFalse(marker.exists())
        self.assertNotIn('touch', server.capture(name))

    def test_pictures_and_files_are_saved_like_uploads(self):
        thread = self.new_topic('tg-files')
        self.fake.files['files/ph1'] = PNG
        self.fake.files['files/doc1'] = b'a,b\n1,2\n'
        self.fake.message(thread=thread, photo=[{'file_id': 'small', 'file_size': 10}, {'file_id': 'ph1', 'file_size': len(PNG)}],
                          caption='看这个')
        self.fake.message(thread=thread, document={'file_id': 'doc1', 'file_name': '数据 表.csv', 'file_size': 8})
        reply = self.wait_text('ECHO:', thread)
        self.assertIn('看这个', reply)
        saved = sorted(p for p in (self.data / 'uploads').rglob('*') if p.is_file())
        self.assertEqual(len(saved), 2)
        self.assertIn('图片：%s' % next(p for p in saved if p.suffix == '.png'), reply)
        self.assertIn('文件：%s' % next(p for p in saved if p.name.endswith('.csv')), reply)

    @unittest.skipUnless(os.path.exists(FFMPEG), 'needs ffmpeg')
    def test_voice_message_is_transcribed_and_sent(self):
        # No length limit: a 130-second voice note was refused before 2026-12-09. Its transcript, longer than one
        # Telegram message, is echoed in pieces.
        thread = self.new_topic('tg-voice')
        ogg = self.root / 'voice.ogg'
        subprocess.run([FFMPEG, '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=130',
                        '-c:a', 'libopus', '-y', str(ogg)], check=True)
        engine = self.root / 'engine.py'
        engine.write_text('import sys, wave\nwave.open(sys.argv[1]).getnframes()\n'
                          'print("语音里的话\\n" + ("长句子" * 30 + "\\n") * 50)\n')
        (self.data / 'transcription.json').write_text(json.dumps({'ffmpeg': FFMPEG, 'command': [os.path.realpath(sys.executable), str(engine)]}))
        self.fake.files['files/v1'] = ogg.read_bytes()
        self.fake.message(thread=thread, voice={'file_id': 'v1', 'file_size': ogg.stat().st_size, 'duration': 130})
        self.wait_text('🎤 语音里的话', thread)
        start = next(i for i, text in enumerate(self.texts(thread)) if text.startswith('🎤'))
        pieces = self.fake.wait(lambda: self.texts(thread)[start:start + 2] if len(self.texts(thread)) > start + 1 else None,
                                what='second piece')
        self.assertEqual(''.join(pieces).count('长句子'), 1500)
        self.assertIn('语音里的话', self.wait_text('ECHO:', thread))

    def test_agent_sends_files_and_secrets_are_refused(self):
        thread = self.new_topic('tg-send')
        report = self.root / 'report.txt'
        report.write_text('报告内容')
        secret = self.root / '.env'
        secret.write_text('KEY=1')
        answer = self.root / 'answer.md'
        answer.write_text('文件在这：\n[[send-file: %s | 日报]]\n[[send-file: %s]]\n完。' % (report, secret))
        self.fake.message('REPLY:%s' % answer, thread=thread)
        self.wait_text('完。', thread)
        document = self.fake.wait(lambda: self.fake.sent('sendDocument', thread), what='document')[0]
        self.assertEqual(document['document']['filename'], 'report.txt')
        self.assertEqual(document['document']['data'], '报告内容'.encode())
        self.assertEqual(document['caption'], '日报')
        self.wait_text('没发送 .env：文件名像密钥或凭据', thread)
        self.assertNotIn('send-file', self.wait_text('完。', thread))

    def test_long_reply_three_messages_then_the_whole_file(self):
        thread = self.new_topic('tg-long')
        answer = self.root / 'long.md'
        answer.write_text('\n\n'.join('第%d段 ' % i + '内容' * 600 for i in range(12)))
        self.fake.message('REPLY:%s' % answer, thread=thread)
        document = self.fake.wait(lambda: self.fake.sent('sendDocument', thread), what='whole reply')[0]
        self.assertEqual(document['document']['data'].decode(), answer.read_text())
        self.assertEqual(sum(t.startswith('第') for t in self.texts(thread)), 3)

    def test_restart_does_not_repeat_and_catches_up(self):
        thread = self.new_topic('tg-restart')
        self.fake.message('一', thread=thread)
        self.wait_text('ECHO: ', thread)
        self.fake.wait(lambda: server.load(telegram_bridge.STATE, {})['topics'][str(thread)]['last_reply'], what='saved')
        self.bridge.stopped.set()
        time.sleep(1.5)
        # While the bridge is down the session gets a message from elsewhere (the page) and answers it.
        with server.session_lock('tg-restart'):
            server.deliver_message('tg-restart', {'text': '网页发的', 'id': 'web-1'}, server.find_session('tg-restart'))
        time.sleep(3)
        before = len(self.texts(thread))
        self.bridge = self.start_bridge()
        self.wait_text('ECHO: 网页发的', thread)
        time.sleep(3)
        self.assertEqual(sum('ECHO:' in t for t in self.texts(thread)[before:]), 1)

    def test_restart_resumes_messages_fetched_but_not_handled(self):
        # A restart while a voice note was being transcribed lost it without a trace (2026-12-06).
        thread = self.new_topic('tg-inflight')
        gate = threading.Event()
        self.addCleanup(gate.set)

        def stuck(*args):
            gate.wait()
            raise SystemExit  # ends the stopped bridge's worker quietly, as the killed process did

        self.bridge.compose = stuck
        self.fake.message('重启前发的', thread=thread)
        saved = lambda: server.load(telegram_bridge.STATE, {}).get('inflight', {})
        self.fake.wait(saved, what='kept in flight')
        self.bridge.stopped.set()
        time.sleep(1.5)
        self.bridge = self.start_bridge()
        self.assertIn('重启前发的', self.wait_text('ECHO:', thread))
        self.fake.wait(lambda: not saved(), what='handled')
        # One that was already being typed in is not typed again: the user is asked to check.
        self.bridge.stopped.set()
        time.sleep(1.5)
        state = server.load(telegram_bridge.STATE, {})
        state['inflight'] = {'990': {'sending': True, 'message': {
            'message_id': 990, 'text': '打到一半', 'message_thread_id': thread, 'is_topic_message': True,
            'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}}}
        server.save(telegram_bridge.STATE, state)
        echoes = sum('ECHO:' in t for t in self.texts(thread))
        self.bridge = self.start_bridge()
        self.wait_text('可能没发出去', thread)
        self.assertEqual(saved(), {})
        time.sleep(2)
        self.assertEqual(sum('ECHO:' in t for t in self.texts(thread)), echoes)

    def test_sessions_opens_a_running_session_in_a_topic(self):
        server.create_session('claude', 'existing')
        time.sleep(1.5)
        self.fake.message('/sessions')
        self.fake.press(self.button('在 TG 打开：Claude · existing'))
        thread = self.fake.wait(lambda: next((p['message_thread_id'] for p in self.fake.sent('sendMessage')
                                              if p.get('message_thread_id') and '已连接' in p['text']), None), what='bound')
        self.fake.message('你在吗', thread=thread)
        self.assertIn('你在吗', self.wait_text('ECHO:', thread))

    def test_topic_made_by_the_user_asks_for_an_agent_then_sends(self):
        self.fake.message('先记下这句', thread=777)
        self.fake.press(self.button('Claude', 777), thread=777)
        self.wait_text('已连接', 777)
        self.assertIn('先记下这句', self.wait_text('ECHO:', 777, timeout=40))
        self.assertEqual(self.fake.sent('createForumTopic'), [])

    def test_new_and_sessions_work_inside_topics(self):
        # Threaded mode can put what looks like the main chat into a topic: /new there uses that topic.
        self.fake.message('/new tg-in', thread=778)
        self.fake.press(self.button('Claude', 778), thread=778)
        self.wait_text('已连接', 778)
        self.assertEqual(self.session_of(778), 'tg-in')
        self.assertEqual(self.fake.sent('createForumTopic'), [])
        self.assertEqual(self.fake.sent('editForumTopic')[-1]['name'], 'Claude · tg-in')
        # From a topic that has a session, /new makes a new topic.
        self.fake.message('/new tg-more', thread=778)
        self.wait_text('会新建一个话题', 778)
        self.fake.press(self.button('Claude', 778), thread=778)
        self.fake.wait(lambda: self.fake.sent('createForumTopic'), what='new topic')
        self.assertEqual(self.session_of(778), 'tg-in')
        # /sessions in an empty topic opens the picked session there.
        server.create_session('claude', 'tg-free')
        time.sleep(1.5)
        self.fake.message('/sessions', thread=779)
        self.assertIn('tg-more（已在话题', self.wait_text('正在运行的会话', 779))
        self.fake.press(self.button('在这个话题打开：Claude · tg-free', 779), thread=779)
        self.wait_text('已连接', 779)
        self.assertEqual(self.session_of(779), 'tg-free')

    def test_sessions_started_elsewhere_get_a_topic_once(self):
        class Badges:
            calls = []

            def read_everywhere(self, key, ref):
                self.calls.append((key, ref))
        saved = server.badges
        server.badges = Badges()
        self.addCleanup(setattr, server, 'badges', saved)
        with patch.object(telegram_bridge, 'ADOPT_EVERY', 1), patch.object(telegram_bridge, 'ADOPT_AFTER', 2):
            self.fake.wait(lambda: self.bridge.state.get('adopt_since'), what='adopting on')
            time.sleep(1.1)
            own = self.new_topic('tg-own')   # made from Telegram: bound once, not adopted again
            server.create_session('claude', 'tg-web')
            topic = self.fake.wait(lambda: next((p for p in self.fake.sent('createForumTopic') if p['name'] == 'Claude · tg-web'), None),
                                   what='adopted')
            thread = self.fake.wait(lambda: next((t for t, b in self.bridge.state['topics'].items() if b['session'] == 'tg-web'), None),
                                    what='bound')
            time.sleep(3)
            self.assertEqual([p['name'] for p in self.fake.sent('createForumTopic')], ['Claude · tg-own', topic['name']])
            self.assertEqual(self.session_of(own), 'tg-own')
            # Its answers to the page come here and count as read on the iPhone badge.
            with server.session_lock('tg-web'):
                server.deliver_message('tg-web', {'text': '网页发的', 'id': 'web-2'}, server.find_session('tg-web'))
            self.wait_text('ECHO: 网页发的', int(thread))
            key, ref = self.fake.wait(lambda: Badges.calls and Badges.calls[-1], what='badge read')
            self.assertTrue(key.startswith('tg-web:'))
            self.assertEqual(len(ref), 3)
            # A topic the user ended is not made again.
            self.bridge.end(int(thread), '话题已删除', announce=False)
            time.sleep(2.5)
            self.assertEqual(len(self.fake.sent('createForumTopic')), 2)

    def test_usage_for_the_topic_agent_and_everywhere(self):
        now = time.time()
        claude = {'windows': [{'minutes': 300, 'used': 38, 'reset_at': now + 3 * 3600 + 125}],
                  'account_label': 'ab***@example.com'}
        codex = {'windows': [{'minutes': 10080, 'used': 12.5, 'reset_at': now + 2 * 86400 + 630}], 'reset_count': 2}
        with patch.object(telegram_bridge.model_catalogs, 'claude_usage', lambda command, cwd: claude), \
                patch.object(telegram_bridge.model_catalogs, 'codex_usage', lambda command, cwd: codex):
            thread = self.new_topic('tg-usage')
            self.fake.message('/usage', thread=thread)
            done = self.fake.wait(lambda: next((p['text'] for p in self.fake.sent('editMessageText') if '账号额度' in p['text']), None),
                                  what='usage')
            self.assertEqual(done, '<b>Claude 账号额度</b>（ab***@example.com）\n• 5 小时额度：剩余 <b>62%</b> · 距离刷新 3 小时 2 分钟')
            self.fake.message('/usage')
            both = self.fake.wait(lambda: next((p['text'] for p in self.fake.sent('editMessageText') if 'Codex 账号额度' in p['text']), None),
                                  what='usage everywhere')
            self.assertIn('<b>Claude 账号额度</b>', both)
            self.assertIn('• 7 天额度：剩余 <b>87.5%</b> · 距离刷新 2 天 10 分钟\n剩余重置 2 次', both)

    def test_screen_and_cancel(self):
        thread = self.new_topic('tg-cancel')
        self.fake.message('/screen', thread=thread)
        self.assertIn('<pre>', self.wait_text('bypass permissions', thread))
        self.fake.message('慢一点', thread=thread)
        self.wait_text('⏳ 运行中', thread)
        before = len(self.texts(thread))
        self.fake.press(self.button('看屏幕', thread), thread=thread)
        self.fake.wait(lambda: any('<pre>' in t for t in self.texts(thread)[before:]), what='screen from the button')
        self.fake.message('/cancel', thread=thread)
        self.wait_text('已按 Esc', thread)
        self.fake.wait(lambda: any('没有新的答复' in p['text'] for p in self.fake.sent('editMessageText')), what='no reply')


    def test_close_kills_the_session_and_unbinds(self):
        thread = self.new_topic('tg-close')
        self.fake.message('/close', thread=thread)
        self.fake.press(self.button('确认关闭', thread), thread=thread)
        self.fake.wait(lambda: self.fake.sent('deleteForumTopic'), what='topic deleted')
        self.assertRaises(KeyError, server.find_session, 'tg-close')
        self.assertTrue(self.bridge.topic(thread)['closed'])
        self.assertEqual([p['message_thread_id'] for p in self.fake.sent('deleteForumTopic')], [thread])
        self.assertEqual(self.fake.sent('editForumTopic'), [])


class PieceTest(unittest.TestCase):
    def test_blocked_paths(self):
        home = Path.home()
        for path in (home / '.ssh/id_ed25519', home / 'proj/.env', home / 'proj/.env.local', home / 'a/credentials.json',
                     home / '.codex/auth.json', home / '.openclaw/openclaw.json', home / 'x/server.pem',
                     home / '.agent-chat/auth.json', home / 'x/api_token.txt'):
            self.assertTrue(telegram_bridge.blocked_path(str(path)), path)
        for path in (home / 'proj/.env.example', home / 'proj/report.pdf', home / '.openclaw/workspace/note.md',
                     home / 'proj/tokenizer.py'):
            self.assertEqual(telegram_bridge.blocked_path(str(path)), '', path)

    def test_commands_threads_and_quotes(self):
        self.assertEqual(telegram_bridge.command_of({'text': '/new@my_bot 修 bug'}), ('new', '修 bug'))
        self.assertEqual(telegram_bridge.command_of({'text': '不是命令 /new'}), ('', ''))
        self.assertIsNone(telegram_bridge.thread_of({'message_thread_id': 5}))
        self.assertEqual(telegram_bridge.thread_of({'message_thread_id': 5, 'is_topic_message': True}), 5)
        created = {'message_id': 5, 'forum_topic_created': {'name': 'x'}}
        self.assertEqual(telegram_bridge.quoted({'reply_to_message': created}, 5), '')
        reply = {'reply_to_message': {'message_id': 9, 'from': {'is_bot': True}, 'text': '第一行\n第二行'}}
        self.assertEqual(telegram_bridge.quoted(reply, 5), '> 引用你（Agent）之前的答复：\n> 第一行\n> 第二行')
        reply['quote'] = {'text': '第二行'}
        self.assertEqual(telegram_bridge.quoted(reply, 5), '> 引用你（Agent）之前的答复：\n> 第二行')

    def test_menu_footer_not_a_numbered_message(self):
        self.assertTrue(telegram_bridge.menu_showing('❯ 1. Yes\n  2. No\n\nEnter to select · Esc to cancel'))
        self.assertTrue(telegram_bridge.menu_showing('› 1. A\n\nenter submit   ⌃] skip   ⇧→ main prompt'))
        self.assertFalse(telegram_bridge.menu_showing('❯ 1. 先做这个\n⏺ 好的\n' + '─' * 20 + '\n❯ \n  ⏵⏵ bypass permissions on'))


if __name__ == '__main__':
    unittest.main()
