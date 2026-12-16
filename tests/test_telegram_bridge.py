"""The Telegram bridge end to end: a fake Bot API over HTTP, real tmux (its own socket), the real server functions
(create_session, deliver_message, session locks, reply records) and a fake Claude CLI in the pane."""
import http.client
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from http.server import ThreadingHTTPServer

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
        cls.tmp = tempfile.TemporaryDirectory(prefix='agentchat-tg-', dir='/tmp')  # macOS Unix sockets have a short path limit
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
        poller = threading.Thread(target=bridge.start, daemon=True)
        poller.start()
        # The fake records the call before the client finishes reading its HTTP body.
        # Stop and drain that read before closing the connection during a quick test.
        self.addCleanup(poller.join, 2)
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

    def new_topic(self, nickname='', agent='Claude'):
        """Safe to call more than once in a test: it waits for this /new's prompt, topic and greeting."""
        asks, made = len(self.fake.sent('sendMessage', 0)), len(self.fake.sent('createForumTopic'))
        bound = {p['message_thread_id'] for p in self.fake.sent('sendMessage') if p.get('message_thread_id') and '已连接' in p['text']}
        self.fake.message('/new ' + nickname if nickname else '/new')
        prompt = self.fake.wait(lambda: next((p for p in self.fake.sent('sendMessage', 0)[asks:] if self.fake.buttons(p)), None), what='prompt')
        self.fake.press(next(b['callback_data'] for b in self.fake.buttons(prompt) if b['text'] == agent))
        topic = self.fake.wait(lambda: self.fake.sent('createForumTopic')[made:], what='topic')[-1]
        thread = self.fake.wait(lambda: next((p['message_thread_id'] for p in self.fake.sent('sendMessage')
                                              if p.get('message_thread_id') and '已连接' in p['text']
                                              and p['message_thread_id'] not in bound), None), what='bound')
        self.assertTrue(topic['name'].startswith(agent + ' · '))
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

    def agy_chat(self):
        self.enterContext(patch.object(server, 'AGY_WORK', False))
        fixture = self.data / 'headless.py'
        fixture.write_text('''import json, os, stat, sys
from pathlib import Path
args = sys.argv[1:]
assert '--dangerously-skip-permissions' not in args
assert stat.S_ISFIFO(os.fstat(0).st_mode), 'agy headless needs a pipe to avoid interactive login'
if Path(__file__).with_suffix('.logged-out').exists():
    sys.exit('Please sign in. DO_NOT_FORWARD')
if args == ['login', '--status']:
    sys.exit(0)
if args == ['models']:
    if Path(__file__).with_suffix('.timeout').exists():
        sys.exit('Fetching available models...\\nError: timed out waiting for available models DO_NOT_FORWARD')
    print('gemini-test-low\\tGemini Test (Low)\\ngemini-test-high\\tGemini Test (High)\\nfixed\\tFixed')
    sys.exit()
def report(name, data):
    print(json.dumps({'status':'SUCCESS','command':{'name':name,'data':data}}))
    sys.exit()
if args == ['usage', '--json']:
    report('usage', {'groups':[{'name':'Gemini & Co', 'buckets':[
        {'window':'5h','remaining_fraction':0.625,'reset_time':'2030-01-01T00:00:00Z'},
        {'window':'weekly','remaining_amount':0}, {'window':'daily'}, {'window':'extra','disabled':True}]}]})
model = args[args.index('--model')+1] if '--model' in args else 'fixed'
effort = args[args.index('--effort')+1] if '--effort' in args else ('low' if model == 'gemini-test' else None)
if '-p' in args:
    assert model in ('fixed', 'gemini-test')
    levels = ['low', 'high'] if model == 'gemini-test' else []
    if effort and effort not in levels:
        sys.exit('invalid model selection: DO_NOT_FORWARD')
    if args[args.index('-p')+1] == '/effort':
        report('effort', {'adjustable':bool(levels),'current':effort,'available':levels})
    report('model', {'id':model + '-' + effort if effort else model,'effort':effort})
assert '--disable-slash-commands' in args and '--sandbox' in args
assert 'command(*)' in json.loads(args[args.index('--settings') + 1])['permissions']['deny']
event = json.loads(sys.stdin.readline())
assert event['event'] == 'user'
prompt = event['message']['content']
if prompt == 'check selection':
    prompt = model + ' ' + str(effort)
if prompt == 'signed out':
    print('Error: not signed in; run agy login', file=sys.stderr)
    sys.exit(1)
continued = '--conversation' in args
if continued:
    assert args[args.index('--conversation') + 1] == 'abcdef00-1234-1234-1234-123456789abc'
print(json.dumps({'event':'step','step':{'text_delta':'DONT_SEND_PARTIAL'}}))
if prompt == 'stream test':
    import time
    cid = 'abcdef00-1234-1234-1234-123456789abc'
    print(json.dumps(dict(event='init', conversation_id=cid)))
    def delta(kind, text):
        print(json.dumps(dict(event='step_update', step_update=dict(step_type=kind, text_delta=text,
              step_index=2, state='ACTIVE', conversation_id=cid))), flush=True)
    delta('thought', 'NEVER_PUBLISH')
    delta('agent_response', '生成片段。')
    sys.stderr.write('NEVER_PUBLISH' * 20000)
    time.sleep(3.5)
    delta('agent_response', '下一段。')
    time.sleep(4.5)
print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':('continued: ' if continued else 'new: ') + prompt,
    'conversation_id':'abcdef00-1234-1234-1234-123456789abc'}}))
''')
        self.enterContext(patch.dict(server.AGENTS['agy'], {'command': shlex.join([sys.executable, str(fixture)])}))
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=lambda: httpd.serve_forever(poll_interval=.02), daemon=True).start()
        self.addCleanup(httpd.shutdown)
        cookie = 'agent_chat=' + server.new_login(False)

        def web(action, body=None):
            conn = http.client.HTTPConnection(*httpd.server_address, timeout=7)
            try:
                path = action if action.startswith('/api/') else '/api/sessions/agy-test/' + action
                conn.request('GET' if body is None else 'POST', path,
                             body=body if body is None or isinstance(body, bytes) else json.dumps(body),
                             headers={'X-Agent-Chat': '1', 'Cookie': cookie, 'Content-Type': 'application/json'})
                result = conn.getresponse()
                return result.status, json.loads(result.read())
            finally:
                conn.close()

        thread = self.new_topic('agy-test', agent='Antigravity')
        self.fake.wait(lambda: server.find_session('agy-test').get('_agent_process'), what='agy pane process')
        return thread, web, fixture

    @unittest.skipUnless(os.path.exists(FFMPEG), 'needs ffmpeg')
    def test_agy_voice_on_telegram_and_web_keeps_file_access_off(self):
        thread, web, _ = self.agy_chat()
        audio = subprocess.check_output([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
                                         '-c:a', 'libopus', '-f', 'ogg', '-'])
        engine = 'import sys, wave; assert wave.open(sys.argv[1]).getnframes() > 0; print("语音测试")'
        (self.data / 'transcription.json').write_text(json.dumps({'ffmpeg': FFMPEG, 'command': [sys.executable, '-c', engine]}))
        self.fake.files['files/recording'] = audio
        self.fake.message(thread=thread, voice={'file_id': 'recording', 'file_size': len(audio)})
        self.fake.message(thread=thread, photo=[{'file_id': 'photo'}])
        self.wait_text('不支持图片', thread, timeout=6)
        self.wait_text('🎤 语音测试', thread, timeout=6)
        self.wait_text('new: 语音测试', thread)
        self.assertFalse(self.data.joinpath('uploads').exists())
        self.assertEqual([c['file_id'] for c in self.fake.sent('getFile')], ['recording'])
        path = 'voice?agent=agy&created=%d&id=web-voice' % self.bridge.topic(thread)['created']
        self.assertEqual(web(path + '&attach=x', audio)[0], 400)
        self.assertEqual(web(path, audio), (200, {}))
        self.wait_text('continued: 语音测试', thread)
        self.assertEqual(web(path, audio), (200, {'duplicate': True}))
        self.assertEqual(web('output')[1]['text'].count('continued: 语音测试'), 1)

    def test_agy_structured_reply_shared_by_web_and_telegram(self):
        thread, web, fixture = self.agy_chat()
        self.assertEqual(web('send', {'id': 'web-1', 'text': '你好\nGemini'})[0], 200)
        self.assertIn('Gemini', self.wait_text('new: 你好', thread))
        self.assertEqual(web('send', {'id': 'web-1', 'text': 'do not retry'}), (200, {'duplicate': True}))
        local_file = self.data / 'not-for-telegram.txt'
        local_file.write_text('Only the reply, never this file')
        self.fake.message(f'follow [[send-file: {local_file} | no]]', thread=thread)
        self.wait_text('continued: follow', thread)
        self.assertFalse(self.fake.sent('sendDocument', thread))
        code, body = web('output')
        self.assertEqual(code, 200)
        self.assertEqual(body['session']['agent'], 'agy')
        self.assertIn('continued: follow', body['text'])
        self.assertNotIn('DONT_SEND_PARTIAL', body['text'])
        self.assertFalse(any('DONT_SEND_PARTIAL' in msg for msg in self.texts(thread)))
        fixture.with_suffix('.timeout').touch()
        self.fake.message('/model', thread=thread)
        timed_out = self.wait_text('没成功', thread)
        self.assertIn('模型列表超时', timed_out)
        self.assertNotIn('DO_NOT_FORWARD', timed_out)
        fixture.with_suffix('.timeout').unlink()
        code, options = web('options')
        self.assertEqual(code, 200, options)
        self.assertEqual(options['current']['model'], 'fixed')
        self.assertEqual(options['models'], [{'id': 'gemini-test', 'label': 'Gemini Test'}, {'id': 'fixed', 'label': 'Fixed'}])
        self.assertEqual(web('options?kind=effort')[1]['efforts'], [])
        self.assertNotEqual(web('model', {'model': 'unknown'})[0], 200)
        self.assertEqual(web('model', {'model': 'gemini-test'})[0], 200)
        self.fake.message('/effort', thread=thread)
        self.button('✓ low', thread)
        self.fake.press(self.button('high', thread), thread=thread)
        self.fake.wait(lambda: any('已切换到 high' in p['text'] for p in self.fake.sent('editMessageText')))
        session = web('output')[1]['session']
        self.assertEqual((session['model'], session['effort']), ('gemini-test', 'high'))
        code, failure = web('effort', {'effort': 'max'})
        self.assertNotEqual(code, 200)
        self.assertIn('不支持这个档位', failure['error'])
        self.fake.message('check selection', thread=thread)
        self.wait_text('continued: gemini-test high', thread)
        self.assertEqual(web('effort', {'effort': 'low'})[0], 200)
        self.assertEqual(web('new', {})[0], 200)
        self.assertEqual(web('output')[1]['session']['effort'], 'low')
        self.fake.message('/model', thread=thread)
        self.button('✓ Gemini Test', thread)
        self.fake.press(self.button('Fixed', thread), thread=thread)
        self.fake.wait(lambda: web('output')[1]['session']['model'] == 'fixed')
        self.assertIsNone(web('output')[1]['session']['effort'])
        self.fake.message('/effort', thread=thread)
        self.wait_text('没有可切换', thread)
        code, quota = web('/api/usage/agy')
        self.assertEqual(code, 200, quota)
        self.assertEqual(quota['windows'][0]['reset_at'], 1893456000)
        self.fake.message('/usage', thread=thread)
        usage = self.fake.wait(lambda: next((p['text'] for p in self.fake.sent('editMessageText')
                                            if 'Antigravity 账号额度' in p['text']), None))
        for part in ('Gemini &amp; Co', '5 小时', '62.5%', '7 天', '剩余 0', '未提供', '未启用'):
            self.assertIn(part, usage)
        self.fake.message('fresh context', thread=thread)
        self.wait_text('new: fresh context', thread)
        self.fake.message('signed out', thread=thread)
        self.wait_text(server.agy_session.LOGIN, thread)
        self.assertTrue(web('output')[1]['session']['reply']['error'])
        fixture.with_suffix('.logged-out').touch()
        for path in ('options', 'options?kind=effort', '/api/usage/agy'):
            code, result = web(path)
            self.assertNotEqual(code, 200)
            self.assertEqual(result['error'], server.agy_session.LOGIN)

    def test_agy_preview_is_disposable_and_separate_from_final(self):
        thread, web, _ = self.agy_chat()
        self.assertEqual(web('send', {'id': 'preview-1', 'text': 'stream test'})[0], 200)
        self.fake.wait(lambda: any('生成片段' in s for s in self.texts(thread)), what='first preview')
        data = web('output')[1]
        self.assertIn('生成片段', data['session']['draft_answer'])
        self.assertNotIn('生成片段', data['text'])
        self.assertFalse(data['session']['reply']['id'])
        self.fake.wait(lambda: any('下一段' in p.get('text', '') for p in self.fake.sent('editMessageText')),
                       what='edited preview')
        self.wait_text('new: stream test', thread)
        self.fake.wait(lambda: self.fake.sent('deleteMessage'), what='progress deleted')
        self.assertNotIn('draft_answer', web('output')[1]['session'])
        self.assertNotIn('NEVER_PUBLISH', str(self.fake.calls))
        self.assertEqual(sum('new: stream test' in s for s in self.texts(thread)), 1)

    def test_agy_login_stays_out_of_chat(self):
        self.enterContext(patch.object(server, 'AGY_WORK', False))
        fixture = self.data / 'login_cli.py'
        fixture.write_text("""import sys
from pathlib import Path
done = Path(__file__).with_suffix('.done')
if sys.argv[1:] == ['login', '--status']:
    sys.exit(0 if done.exists() else 1)
assert sys.argv[1:] == ['login', '--no-browser']
print('https://accounts.google.com/o/oauth2/auth?state=fixture-state&code_challenge=fixture-pkce&code_challenge_method=S256&response_type=code&redirect_uri=https%3A%2F%2Fantigravity.google%2Fcallback', flush=True)
code = input()
if code == 'fixture-network':
    sys.exit('Error: token exchange failed due to a network error (check firewall/proxy settings): '
             'Post "https://oauth2.googleapis.com/token": net/http: TLS handshake timeout ' + code)
if code == 'fixture-no-session':
    sys.exit(0)
if code != 'fixture-approval':
    sys.exit('raw diagnostic that must not be forwarded')
done.touch()
""")
        self.enterContext(patch.dict(server.AGENTS['agy'], {'command': shlex.join([sys.executable, str(fixture)])}))
        # The macOS GUI binary exits 0 with plain text under launchd unless explicitly run as a CLI.
        tailscale = self.data / 'Tailscale'
        tailscale.write_text('#!' + sys.executable + '\n' + """import json, os, sys
assert sys.argv[1:] == ['serve', 'status', '--json']
if os.getenv('TAILSCALE_BE_CLI') != '1':
    print('The Tailscale GUI failed to start')
else:
    print(json.dumps({'Web': {
        'host.example.ts.net:443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:1'}}},
        'host.example.ts.net:11443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:%d'}}},
    }}))
""" % server.PORT)
        tailscale.chmod(0o700)
        self.enterContext(patch.object(telegram_bridge, 'TAILSCALE', str(tailscale)))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('TERM', None)
        os.environ.pop('TAILSCALE_BE_CLI', None)
        thread = self.new_topic('agy-auth', agent='Antigravity')
        self.fake.wait(lambda: server.find_session('agy-auth').get('_agent_process'))
        self.fake.message('/login', thread=thread)
        prompt = self.fake.wait(lambda: next((p for p in self.fake.sent('sendMessage', thread)
                                             if 'HTTPS' in p['text'] or self.fake.buttons(p)), None))
        self.assertTrue(self.fake.buttons(prompt), prompt['text'])
        created = self.bridge.topic(thread)['created']
        self.assertEqual(self.fake.buttons(prompt)[0]['url'], f'https://host.example.ts.net:11443/#agy-login=agy-auth:{created}')
        self.assertNotIn('TAILSCALE_BE_CLI', os.environ)
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        cookie = server.COOKIE + '=' + server.new_login(False)

        def login(op, user=cookie, **fields):
            conn = http.client.HTTPConnection(*httpd.server_address, timeout=10)
            try:
                conn.request('POST', '/api/sessions/agy-auth/agy-login', json.dumps({'created': created, 'op': op, **fields}),
                             headers={'X-Agent-Chat': '1', 'Cookie': user, 'Content-Type': 'application/json'})
                res = conn.getresponse()
                return res.status, json.loads(res.read())
            finally:
                conn.close()

        self.assertEqual(login('start', user='')[0], 401)
        self.assertEqual(login('start', created=created-1)[0], 409)
        status, info = login('start')
        self.assertEqual(status, 200, info)
        self.assertIn('accounts.google.com', info['url'])
        self.assertEqual(login('start')[1], info)
        other = server.COOKIE + '=' + server.new_login(False)
        self.assertEqual(login('finish', user=other, flow=info['flow'], code='fixture-approval')[0], 409)
        self.assertEqual(login('cancel', flow=info['flow'])[0], 200)
        self.assertEqual(login('finish', flow=info['flow'], code='fixture-approval')[0], 409)
        with patch.object(server.agy_login, 'LIFETIME', .1):
            flow = login('start')[1]['flow']
            self.fake.wait(lambda: server.google_login.proc is None, what='expired login process reaped')
            self.assertEqual(login('finish', flow=flow, code='fixture-approval')[0], 409)
        flow = login('start')[1]['flow']
        status, bad = login('finish', flow=flow, code='wrong')
        self.assertEqual(status, 409)
        self.assertNotIn('raw diagnostic', str(bad))
        for code, expected in [('fixture-network', '无法连接 Google'), ('fixture-no-session', '仍显示未登录')]:
            flow = login('start')[1]['flow']
            status, bad = login('finish', flow=flow, code=code)
            self.assertEqual(status, 409)
            self.assertIn(expected, bad['error'])
            self.assertNotIn(code, str(bad))
            self.assertNotIn('Post "', str(bad))
            self.assertIsNone(server.google_login.proc)
        flow = login('start')[1]['flow']
        self.assertEqual(login('finish', flow=flow, code='fixture-approval'), (200, {'logged_in': True}))
        self.assertEqual(login('finish', flow=flow, code='fixture-approval')[0], 409)
        self.assertEqual(login('start'), (200, {'logged_in': True}))
        self.fake.message('/login', thread=thread)
        self.wait_text('Antigravity 已登录', thread)
        self.fake.message('4/fixture-private-code-not-for-chat', thread=thread)
        self.wait_text('不要把授权码发到聊天', thread)
        self.fake.message(thread=thread, caption='说明\n4/fixture-private-code-not-for-chat', photo=[{'file_id':'blocked'}])
        self.fake.wait(lambda: sum('不要把授权码发到聊天' in text for text in self.texts(thread)) == 2)
        self.assertFalse(self.fake.sent('getFile'))
        for output in (str(self.fake.calls), server.capture('agy-auth'), str(server.load(telegram_bridge.STATE, {}))):
            for private in ('fixture-state', 'fixture-pkce', 'fixture-approval', 'fixture-private-code'):
                self.assertNotIn(private, output)

    def test_agy_busy_selection_is_refused_and_stays_local_to_the_pane(self):
        a, b = [server.agy_session.Session(['agy'], self.data) for _ in range(2)]
        self.assertEqual(a.dispatch({'action': 'select', 'model': 'gemini-test', 'effort': 'low'}), {})
        a.working = True
        self.assertIn('正在回答', a.dispatch({'action': 'select', 'model': 'fixed', 'effort': None})['error'])
        self.assertEqual(a.dispatch({'action': 'status'})['effort'], 'low')
        self.assertIsNone(b.dispatch({'action': 'status'})['model'])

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

    def test_external_loss_keeps_topic_without_writing_to_replacement(self):
        thread = self.new_topic('tg-gone')
        subprocess.run([REAL_TMUX, '-L', self.socket, 'kill-session', '-t', '=tg-gone'], check=True)
        self.wait_text('已断开', thread, timeout=9)
        self.assertFalse(self.bridge.topic(thread).get('closed'))
        self.assertEqual(self.bridge.topic(thread)['phase'], 'offline')
        server.create_session(server.SHELL_ONLY, 'tg-gone')
        self.fake.message('do-not-type', thread=thread)
        self.wait_text('没发给 Agent', thread)
        time.sleep(2.5)
        self.assertNotIn('do-not-type', server.capture('tg-gone'))
        self.assertFalse(self.fake.sent('deleteForumTopic'))
        self.assertEqual(sum('已断开' in t for t in self.texts(thread)), 1)

    def test_confirmed_close_without_delete_permission_stays_closed(self):
        thread = self.new_topic('tg-protected')
        self.fake.fail['deleteForumTopic'] = [(400, 'Bad Request: not enough rights')]
        self.fake.message('/close', thread=thread)
        self.fake.press(self.button('确认关闭', thread), thread=thread)
        self.fake.wait(lambda: self.fake.sent('editForumTopic'), what='closed title')
        self.assertTrue(self.bridge.topic(thread)['closed'])
        self.fake.message('还在吗', thread=thread)
        self.wait_text('这个话题的会话已结束', thread)
        self.assertEqual(len(self.fake.sent('deleteForumTopic:failed')), 1)
        self.assertFalse(self.fake.sent('deleteForumTopic'))

    def test_fresh_in_offline_topic_and_web_close_require_current_binding(self):
        thread, web, _ = self.agy_chat()
        self.enterContext(patch.object(server, 'bridge', self.bridge))
        bound = self.bridge.topic(thread)
        old = web('output')[1]['session']
        server.close_session('agy-test')
        self.wait_text('已断开', thread)
        self.fake.message('/sessions', thread=thread)
        self.wait_text('待恢复', thread)
        self.assertNotIn('resume', {c['command'] for c in self.fake.sent('setMyCommands')[-1]['commands']})
        self.fake.press(self.button('新建对话', thread), thread=thread)
        self.wait_text('改接空白对话', thread)
        self.assertFalse(server.list_sessions('agy-test'))
        self.fake.press(self.button('确认', thread), thread=thread)
        self.fake.wait(lambda: bound['phase'] == 'active', what='fresh binding')
        self.assertEqual(len(self.fake.sent('createForumTopic')), 1)
        self.assertFalse(self.fake.sent('deleteForumTopic'))
        self.assertEqual(web('send', {'run': old['run'], 'binding': old['binding'], 'text': 'stale'})[0], 409)
        self.assertEqual(web('kill', {'confirm': 'agy-test', 'run': old['run'], 'binding': old['binding']})[0], 409)
        current = web('output')[1]['session']
        self.assertNotEqual(old['run'], current['run'])
        self.assertEqual(web('kill', {'confirm': 'agy-test', 'run': current['run'], 'binding': current['binding']})[0], 200)
        self.assertEqual([p['message_thread_id'] for p in self.fake.sent('deleteForumTopic')], [thread])
        self.assertTrue(bound['closed'])
        self.assertFalse(self.bridge.recovery.cards())

    def test_never_types_into_a_shell(self):
        name = server.create_session(server.SHELL_ONLY, 'tg-shell')
        created = server.find_session(name)['created']
        bridge = self.bridge
        bridge.clock = lambda: created + telegram_bridge.STARTING_SECONDS + 5
        bridge.bind(900, name, created, 'claude', 'Claude · tg-shell')
        marker = self.root / 'pwned'
        self.fake.message('touch %s' % marker, thread=900)
        self.wait_text('没发给 Agent', 900)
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
        # FakeTelegram records the send before returning HTTP 200. Finish the first recovery before
        # simulating the second restart, or it can replay the first answer rather than the in-flight message.
        self.fake.wait(lambda: server.load(telegram_bridge.STATE, {})['topics'][str(thread)]['last_reply'],
                       what='first recovered reply persisted')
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
                patch.object(telegram_bridge.model_catalogs, 'codex_usage', lambda command, cwd: codex), \
                patch.object(telegram_bridge.model_catalogs, 'agy_usage', lambda command, cwd: {'windows': []}):
            thread = self.new_topic('tg-usage')
            self.fake.message('/usage', thread=thread)
            done = self.fake.wait(lambda: next((p['text'] for p in self.fake.sent('editMessageText') if '账号额度' in p['text']), None),
                                  what='usage')
            self.assertEqual(done, '<b>Claude 账号额度</b>（ab***@example.com）\n• 5 小时额度：剩余 <b>62%</b> · 距离刷新 3 小时 2 分钟')
            self.fake.message('/usage')
            both = self.fake.wait(lambda: next((p['text'] for p in self.fake.sent('editMessageText') if 'Codex 账号额度' in p['text']), None),
                                  what='usage everywhere')
            self.assertIn('<b>Claude 账号额度</b>', both)
            self.assertIn('<b>Antigravity 账号额度</b>', both)
            self.assertIn('（北京）',both)
            self.assertIn('• 7 天额度：剩余 <b>87.5%</b> · 距离刷新 2 天 10 分钟\n剩余重置 2 次', both)

    def test_only_screen_replies_expire_from_command_and_button(self):
        thread = self.new_topic('tg-screen')
        with patch.object(telegram_bridge, 'SCREEN_SECONDS', 1):
            start = time.monotonic()
            self.fake.message('/screen', thread=thread)
            self.wait_text('<pre>', thread)
            first = self.fake.next_id
            self.bridge.say(thread, 'keep this message')
            button = self.bridge.button('看屏幕', kind='screen', session='tg-screen')
            time.sleep(.4)
            clicked = time.monotonic()
            self.fake.press(button['callback_data'], thread=thread)
            self.fake.wait(lambda: sum('<pre>' in t for t in self.texts(thread)) == 2)
            second = self.fake.next_id
            self.assertFalse(self.fake.sent('deleteMessage'))
            for mid, requested in ((first, start), (second, clicked)):
                self.fake.wait(lambda: {'chat_id': 42, 'message_id': mid} in self.fake.sent('deleteMessage'),
                               timeout=4, what='screen deleted')
                self.assertGreaterEqual(time.monotonic() - requested, 1)
            self.assertEqual(len(self.fake.sent('deleteMessage')), 2)

    def test_screen_delete_survives_restart(self):
        thread = self.new_topic('tg-screen-restart')
        before = time.time()
        self.fake.message('/screen', thread=thread)
        self.wait_text('<pre>', thread)
        mid = self.fake.next_id

        def saved():
            return server.load(telegram_bridge.STATE, {}).get('screen_expiry', {}).get('1:42', {})

        pending = self.fake.wait(saved, timeout=3, what='saved screen deadline')
        self.assertEqual(list(pending), [str(mid)])
        self.assertGreaterEqual(pending[str(mid)], before + 60)
        self.assertLessEqual(pending[str(mid)], time.time() + 60)
        self.bridge.stopped.set()
        self.assertFalse(self.fake.sent('deleteMessage'))
        state = server.load(telegram_bridge.STATE, {})
        state['screen_expiry']['1:43'] = {'111': before}
        state['screen_expiry']['2:42'] = {'222': before}
        server.save(telegram_bridge.STATE, state)
        self.bridge = self.start_bridge(clock=lambda: time.time() + 61)
        self.fake.wait(lambda: self.fake.sent('deleteMessage'), timeout=3, what='overdue screen removed')
        self.fake.wait(lambda: not saved(), timeout=3, what='delete acknowledged')
        self.assertEqual(self.fake.sent('deleteMessage'), [{'chat_id': 42, 'message_id': mid}])
        self.assertEqual(server.load(telegram_bridge.STATE, {})['screen_expiry'],
                         {'1:42': {}, '1:43': {'111': before}, '2:42': {'222': before}})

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


class PiReplyTest(unittest.TestCase):
    """Drive individual polls against a real journal, persisted topic and loopback Bot API."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'pi.jsonl'
        self.path.write_text('{"type":"session","id":"fixture"}\n')
        self.fake = FakeTelegram()
        self.addCleanup(self.fake.close)
        self.client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=self.fake.port, secure=False)
        self.addCleanup(self.client.close)
        self.enterContext(patch.object(server, 'DATA', self.root))
        row = dict(name='sample', agent='pi', created=1, run='run', pane='pane',
                   _agent_process=(1, 1), state='idle', dead=False)
        self.enterContext(patch.object(server, 'list_sessions', side_effect=lambda name: [row.copy()]))
        self.enterContext(patch.object(server, 'tmux', return_value=f'\t\t{self.path}\t\n'))
        self.screen = self.enterContext(patch.object(server, 'screen', return_value=''))
        self.bridge = self.restart()
        self.stamp = self.bridge.now_ms() + 10
        self.leaf = None

    def restart(self):
        return telegram_bridge.Bridge(server, self.client, 42, home=self.root)

    def append(self, text, reason='stop', role='assistant'):
        with self.path.open('a') as f:
            json.dump(dict(type='message', id=text, parentId=self.leaf, timestamp=self.stamp,
                           message=dict(role=role, stopReason=reason, content=[dict(type='text', text=text)])), f)
            f.write('\n')
        self.leaf = text

    def poll(self):
        self.bridge.watch_topic(7, self.bridge.topic(7))
        return [m['text'] for m in self.fake.sent('sendMessage', 7) if not m['text'].startswith('⏳')]

    def test_pi_catches_up_in_order_across_failure_and_restart(self):
        self.append('before-binding')
        self.bridge.bind(7, 'sample', 1, 'pi', 'Fixture')
        self.append('ignored-tool', 'toolUse')
        self.append('answer-one')
        self.append('abandoned-branch')
        self.leaf = 'answer-one'
        self.append('followup', None, 'user')
        self.append('answer-two')
        self.fake.fail['sendMessage'] = [(502, 'Bad Gateway')]
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.fake.sent('sendMessage:failed')[0]['text'], 'answer-one')
        self.append('answer-three')
        self.bridge = self.restart()
        self.poll()
        self.bridge = self.restart()
        for _ in range(3):
            answers = self.poll()
        self.assertEqual(answers, ['answer-one', 'answer-two', 'answer-three'])
        self.assertNotIn('answer-one', (self.root / telegram_bridge.STATE).read_text())

    def test_pi_old_cursor_and_24h_limit(self):
        self.bridge.bind(7, 'sample', 1, 'pi', 'Fixture')
        self.append('already-sent')
        self.bridge.topic(7)['last_reply'] = self.bridge.observe(self.bridge.topic(7))['reply']['id']
        self.poll()
        self.assertEqual(self.restart().topic(7)['last_reply_at'], self.stamp)
        self.stamp += 100
        self.append('expired')
        self.stamp += telegram_bridge.REPLY_MAX_AGE + 100
        self.bridge.clock = lambda: self.stamp / 1000
        self.append('recent')
        self.assertEqual(self.poll(), ['recent'])

    def test_pi_new_branch_does_not_replay_delivered_parent(self):
        self.bridge.bind(7, 'sample', 1, 'pi', 'Fixture')
        self.append('parent')
        self.assertEqual(self.poll(), ['parent'])
        self.stamp += 1
        self.append('old-child')
        self.assertEqual(self.poll(), ['parent', 'old-child'])
        self.leaf = 'parent'
        self.stamp += 1
        self.append('new-child')
        self.assertEqual(self.poll(), ['parent', 'old-child', 'new-child'])

    def test_pi_delivers_stop_before_auto_compaction_ends(self):
        self.bridge.bind(7, 'sample', 1, 'pi', 'Fixture')
        self.append('question', None, 'user')
        border = '─' * 74
        self.screen.return_value = '── ⠹ Working ───\n\n' + border
        self.assertEqual(self.poll(), [])
        self.append('please-confirm')
        self.screen.return_value = '── ⠙ Auto-compacting... (escape to cancel) ───\n\n' + border
        self.assertTrue(server.busy(self.screen.return_value, 'pi'))  # terminal controls still busy
        self.assertEqual(self.poll(), ['please-confirm'])
        self.assertNotIn('progress', self.bridge.topic(7))
        self.assertEqual(len(self.fake.sent('deleteMessage')), 1)
        self.bridge = self.restart()
        self.assertEqual(self.poll(), ['please-confirm'])
        self.assertNotIn('progress', self.bridge.topic(7))
        self.append('next question', None, 'user')
        self.append('needs-retry', 'error')
        self.screen.return_value = '── ⠹ Context overflow detected, Auto-compacting... ──\n\n' + border
        self.assertEqual(self.poll(), ['please-confirm'])
        self.assertTrue(self.bridge.topic(7)['progress'])
        self.screen.return_value = ''
        self.append('eventual answer')
        self.assertEqual(self.poll(), ['please-confirm', 'eventual answer'])

    def test_pi_stop_does_not_wait_for_spinner_or_publish_tools(self):
        self.bridge.bind(7, 'sample', 1, 'pi', 'Fixture')
        self.screen.return_value = '── ⠹ Working ───\n\n' + '─'*45
        self.append('plan', 'toolUse')
        self.assertEqual(self.poll(), [])
        self.append('ready-to-read')
        self.assertEqual(self.poll(), ['ready-to-read'])
        self.screen.return_value = ''
        self.assertEqual(self.poll(), ['ready-to-read'])
        self.assertFalse(self.bridge.topic(7).get('progress'))

    def test_pi_delivers_first_answer_while_followup_is_running(self):
        self.bridge.bind(7, 'sample', 1, 'pi', 'Fixture')
        self.append('answer-one')
        self.append('followup', None, 'user')
        self.append('still-working', 'toolUse')
        self.screen.return_value = '── ⠹ Working ' + '─' * 34 + '\n\n' + '─' * 46 + '\n~\n'
        self.assertTrue(server.busy(self.screen.return_value, 'pi'))
        self.assertEqual(self.poll(), ['answer-one'])
        self.assertEqual(self.poll(), ['answer-one'])
        self.append('answer-two')
        self.screen.return_value = ''
        self.assertEqual(self.poll(), ['answer-one', 'answer-two'])
        self.assertEqual(len(self.fake.sent('deleteMessage')), 1)


class PieceTest(unittest.TestCase):
    def test_login_rejects_a_non_google_link(self):
        with tempfile.TemporaryFile() as stream:
            stream.write(b'https://accounts.google.com.example.org/o/oauth2/auth?state=fake\n')
            stream.seek(0)
            with self.assertRaisesRegex(RuntimeError, 'Google'):
                server.agy_login.read_url(stream)

    def test_blocked_paths(self):
        home = Path.home()
        for path in (home / '.ssh/id_ed25519', home / 'proj/.env', home / 'proj/.env.local', home / 'a/credentials.json',
                     home / '.codex/auth.json', home / '.pi/agent/auth.json', home / '.pi/agent/mcp.json',
                     home / '.openclaw/openclaw.json', home / 'x/server.pem',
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
