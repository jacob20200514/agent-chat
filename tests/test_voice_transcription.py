"""Transcription is bounded; a released recording is delivered only to its original agent."""
import concurrent.futures
from contextlib import closing
import http.client
import importlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import voice_transcription as voice

FFMPEG = shutil.which('ffmpeg')


class VoiceAPI(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'AGENT_CHAT_HOME': self.home}))
        self.server = importlib.reload(importlib.import_module('server'))
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), self.server.Handler)
        self.httpd.daemon_threads = True
        self.addCleanup(self.httpd.server_close)
        threading.Thread(target=lambda: self.httpd.serve_forever(poll_interval=0.02), daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.cookie = 'agent_chat=' + self.server.new_login(False)
        self.config = Path(self.home) / 'transcription.json'
        self.enterContext(patch.object(self.server, 'tmux', side_effect=AssertionError('voice must not touch tmux')))

    def request(self, data=b'', *, path='/api/transcribe', method='POST', logged_in=True, **overrides):
        with self.connect() as connection:
            self.start_request(connection, path, method, data, logged_in, overrides)
            return self.response(connection)

    def connect(self):
        return closing(http.client.HTTPConnection(*self.httpd.server_address, timeout=7))

    def start_request(self, connection, path, method, data, logged_in, overrides):
        headers = {'X-Agent-Chat': '1', 'Content-Length': str(len(data))}
        if logged_in:
            headers['Cookie'] = self.cookie
        connection.request(method, path, body=data, headers=headers | overrides)

    def response(self, connection):
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def configure(self, script):
        self.config.write_text(json.dumps({'command': [sys.executable, '-c', script], 'ffmpeg': FFMPEG or sys.executable}))

    def audio(self, fmt, seconds=1):
        if not FFMPEG:
            self.skipTest('ffmpeg required for decoder integration')
        opts = ['-c:a', 'aac', '-movflags', '+frag_keyframe+empty_moov'] if fmt == 'mp4' else ['-c:a', 'libopus']
        return subprocess.check_output([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=400',
                                        '-t', str(seconds), *opts, '-f', fmt, '-'])

    voice_path = '/api/sessions/demo/voice?agent=pi&created=123&id=one-recording'
    live_session = {'name': 'demo', 'agent': 'pi', 'created': 123, 'state': 'unknown', 'dead': False,
                    '_agent_process': (700, 50)}

    def status(self, logged_in=True):
        return self.request(path='/api/sessions/demo/voice?id=one-recording', method='GET', logged_in=logged_in)

    def test_voice_upload_sends_after_browser_disconnects(self):
        # The page lost the reply here; it asks about the message instead of uploading the recording again.
        self.configure('print(1)')
        received, resume, delivered = threading.Event(), threading.Event(), threading.Event()
        self.assertEqual(self.status(logged_in=False)[0], 401)
        self.assertEqual(self.status(), (200, {'sent': False, 'working': False}))

        def transcription(data, _):
            received.set()
            if data != b'recording' or not resume.wait(3):
                raise AssertionError('audio incomplete or transcription did not resume')
            return '后台转好的文字'

        with patch.object(voice, 'transcribe', side_effect=transcription), \
                patch.object(self.server, 'find_session', return_value=self.live_session), \
                patch.object(self.server, 'screen', return_value='Ready'), \
                patch.object(self.server, 'send_text', side_effect=lambda *_: delivered.set()) as send:
            try:
                with self.connect() as connection:
                    self.start_request(connection, self.voice_path, 'POST', b'recording', True, {})
                    self.assertTrue(received.wait(2))
                    send.assert_not_called()
                    connection.sock.shutdown(socket.SHUT_RDWR)
                    self.assertEqual(self.status(), (200, {'sent': False, 'working': True}))
            finally:
                resume.set()
            self.assertTrue(delivered.wait(3))
            for _ in range(100):
                if self.status()[1] == {'sent': True, 'working': False}:
                    break
                time.sleep(0.01)
            self.assertEqual(self.status(), (200, {'sent': True, 'working': False}))
            self.assertEqual(self.send('后台转好的文字', voice_session={'agent': 'pi', 'created': 123}),
                             (200, {'duplicate': True}))
            send.assert_called_once_with('demo', '后台转好的文字')

    def test_voice_upload_uses_send_guards_and_preserves_transcript_for_retry(self):
        self.configure('print(1)')
        current = [self.live_session | {'created': 124}]
        with patch.object(voice, 'transcribe', return_value='转好的文字') as transcription, \
                patch.object(self.server, 'find_session', side_effect=lambda _: current[0]), \
                patch.object(self.server, 'screen', return_value='❯ 1. Yes\n Esc to cancel') as screen, \
                patch.object(self.server, 'send_text') as send:
            self.assertEqual(self.request(b'audio', path=self.voice_path, logged_in=False)[0], 401)
            self.assertEqual(self.request(b'audio', path=self.voice_path, Origin='https://elsewhere.invalid')[0], 403)
            self.assertEqual(self.request(b'audio', path=self.voice_path.partition('?')[0])[0], 400)
            transcription.assert_not_called()
            self.assertEqual(self.request(b'audio', path=self.voice_path)[1]['code'], 'VOICE_SESSION_CHANGED')
            current[0] = self.live_session
            status, result = self.request(b'audio', path=self.voice_path)
            self.assertEqual((status, result['code'], result['text']), (409, 'VOICE_CHOICE_OPEN', '转好的文字'))
            send.assert_not_called()
            screen.return_value = 'Ready'
            self.assertEqual(self.send(result['text'], voice_session={'agent': 'pi', 'created': 123}), (200, {}))
            send.assert_called_once_with('demo', '转好的文字')
            self.assertEqual(transcription.call_count, 2)

    def test_attachments_follow_the_transcript_and_stay_for_retry(self):
        self.configure('print(1)')
        folder = str(self.server.UPLOADS) + '/20261201/'
        lines = ['图片：' + folder + '092411-3d7092.png', '文件：' + folder + '092411-3d06bd-季度_发票.pdf']
        path = self.voice_path + ''.join('&attach=' + quote(line) for line in lines)
        with patch.object(voice, 'transcribe', return_value='看看这两个') as transcription, \
                patch.object(self.server, 'find_session', return_value=self.live_session), \
                patch.object(self.server, 'screen', return_value='❯ 1. Yes\n Esc to cancel') as screen, \
                patch.object(self.server, 'send_text') as send:
            for bad in ('文件：/etc/passwd', '文件：' + folder + '../../auth.json', '随便一句话'):
                self.assertEqual(self.request(b'audio', path=self.voice_path + '&attach=' + quote(bad))[0], 400)
            transcription.assert_not_called()
            status, result = self.request(b'audio', path=path)
            self.assertEqual((status, result['text']), (409, '\n'.join(['看看这两个', *lines])))
            screen.return_value = 'Ready'
            self.assertEqual(self.request(b'audio', path=path)[0], 200)
            send.assert_called_once_with('demo', '\n'.join(['看看这两个', *lines]))

    def test_auth_origin_length_and_disabled_reject_without_reading(self):
        self.assertEqual(self.request(logged_in=False, **{'Content-Length': '10'})[0], 401)
        self.assertEqual(self.request(Origin='https://cross-site.invalid', **{'Content-Length': '10'})[0], 403)
        self.assertEqual(self.request(**{'X-Agent-Chat': '0', 'Content-Length': '10'})[0], 403)
        self.assertEqual(self.request(**{'Content-Length': '10'})[0], 503)
        self.configure('print(1)')
        for length in ('-1', 'NaN', '0'):
            self.assertEqual(self.request(**{'Content-Length': length})[0], 400)
        self.assertEqual(self.request(**{'Content-Length': str(voice.MAX_BYTES + 1)})[0], 413)
        self.assertEqual(self.request(**{'Content-Length': '10', 'Transfer-Encoding': 'chunked'})[0], 400)
        self.assertEqual(self.request(b'not audio')[0], 415)
        self.assertEqual(self.request(b'\x00\x00\x00\x18ftypM4A ', **{'Content-Type': 'image/png'})[0], 422)

    def test_mp4_and_webm_return_text_without_persisting_or_sending_anything(self):
        for fmt in ('mp4', 'webm'):
            self.configure('from pathlib import Path; import sys,wave; p=Path(sys.argv[1]); '
                           'assert p.parent.stat().st_mode & 0o777 == 0o700; '
                           'assert wave.open(str(p)).getframerate()==16000; print("Termius 和 tmux")')
            self.assertEqual(self.request(self.audio(fmt), **{'Content-Type': 'application/octet-stream'}),
                             (200, {'text': 'Termius 和 tmux'}))
        self.assertEqual(sorted(p.name for p in Path(self.home).iterdir()), ['auth.json', 'transcription.json'])

    def test_long_recording_gets_a_longer_deadline_and_silence_is_refused(self):
        # No length limit since 2026-12-09 (130 seconds was refused before); the deadline grows with the audio.
        self.configure('import time; time.sleep(2); print("长录音")')
        with patch.object(voice, 'TRANSCRIBE_TIMEOUT', 1):
            self.assertEqual(self.request(self.audio('webm', 130)), (200, {'text': '长录音'}))
        self.configure('pass')
        self.assertEqual(self.request(self.audio('webm', 2))[1]['code'], 'VOICE_EMPTY')

    def test_timeout_cleans_private_files_and_releases_slot(self):
        audio = self.audio('mp4')
        self.configure('import subprocess,sys; subprocess.run([sys.executable,"-c","import time; time.sleep(30)"])')
        with tempfile.TemporaryDirectory() as scratch, patch.object(tempfile, 'tempdir', scratch), patch.object(voice, 'TRANSCRIBE_TIMEOUT', 1):
            self.assertEqual(self.request(audio)[1]['code'], 'VOICE_TIMEOUT')
            self.assertEqual(list(Path(scratch).iterdir()), [])
        self.configure('import sys; print("sensitive path", file=sys.stderr); sys.exit(1)')
        self.assertEqual(self.request(audio), (503, {'code': 'VOICE_ENGINE', 'error': '本地转写暂不可用，请稍后重试或直接打字。'}))

    def send(self, text='OpenClaw 和 Claude', **extra):
        return self.request(json.dumps({'text': text, 'id': 'one-recording', **extra}).encode(), path='/api/sessions/demo/send')

    def test_voice_text_goes_to_same_live_agent_only_once(self):
        live = {'name': 'demo', 'agent': 'pi', 'created': 123, 'state': 'unknown', 'dead': False, '_agent_process': (700, 50)}
        with patch.object(self.server, 'find_session', return_value=live), patch.object(self.server, 'screen', return_value='Ready'), \
                patch.object(self.server, 'send_text') as send:
            target = {'agent': 'pi', 'created': 123}
            self.assertEqual(self.send(voice_session=target), (200, {}))
            self.assertEqual(self.send(voice_session=target), (200, {'duplicate': True}))
            send.assert_called_once_with('demo', 'OpenClaw 和 Claude')

    def test_voice_send_rechecks_target_before_typing(self):
        live = {'name': 'demo', 'agent': 'pi', 'created': 123, 'state': 'unknown', 'dead': False, '_agent_process': (700, 50)}
        target = {'agent': 'pi', 'created': 123}
        with patch.object(self.server, 'screen', return_value='Ready'), patch.object(self.server, 'send_text') as send:
            for changed in ({'agent': None, 'state': 'exited'}, {'created': 124}, {'agent': 'codex'},
                            {'dead': True}, {'_agent_process': None}):
                with patch.object(self.server, 'find_session', side_effect=[live, live | changed]):
                    self.assertEqual(self.send(voice_session=target)[1]['code'], 'VOICE_SESSION_CHANGED')
            send.assert_not_called()
            # Manual text can still be sent to Shell as before.
            shell = live | {'agent': None, 'state': 'exited', '_agent_process': None}
            with patch.object(self.server, 'find_session', return_value=shell):
                self.assertEqual(self.send(text='manual text'), (200, {}))
            send.assert_called_once_with('demo', 'manual text')

    def test_voice_does_not_select_agent_menu_option(self):
        live = {'name': 'demo', 'agent': 'claude', 'created': 123, 'state': 'unknown', 'dead': False, '_agent_process': (700, 50)}
        with patch.object(self.server, 'find_session', return_value=live), \
                patch.object(self.server, 'screen', return_value='❯ 1. Yes\n Esc to cancel'), \
                patch.object(self.server, 'send_text') as send:
            self.assertEqual(self.send(text='1', voice_session={'agent': 'claude', 'created': 123})[1]['code'], 'VOICE_CHOICE_OPEN')
            send.assert_not_called()

    def test_voice_does_not_answer_the_codebuddy_model_menu(self):
        # CodeBuddy 2.187's /model menu as captured on 2026-12-06: a Telegram voice message typed into it was
        # lost and its Enter applied the highlighted model.
        menu = (' Select Model  Global   Session   (Tab to switch)\n'
                " Switch model for this session only (won't persist).\n\n"
                '   Model                    Cost       Reasoning\n'
                '   hy4flash-free            0.00x      High\n'
                ' ❯ minimax-m4               0.35x    ← High →\n'
                '   deepseek-v4.1-flash ✔    0.11x      Max\n\n'
                ' ╭' + '─' * 96 + '╮\n │ MiniMax-M4' + ' ' * 86 + '│\n ╰' + '─' * 96 + '╯\n\n'
                ' Enter to apply model · ←/→ reasoning effort · Tab to switch scope · Esc to exit\n')
        live = {'name': 'demo', 'agent': 'codebuddy', 'created': 123, 'state': 'unknown', 'dead': False, '_agent_process': (700, 50)}
        with patch.object(self.server, 'find_session', return_value=live), \
                patch.object(self.server, 'screen', return_value=menu), \
                patch.object(self.server, 'send_text') as send:
            self.assertEqual(self.send(text='说清楚', voice_session={'agent': 'codebuddy', 'created': 123})[1]['code'], 'VOICE_CHOICE_OPEN')
            send.assert_not_called()

    def test_busy_upload_does_not_block_other_requests(self):
        self.configure('print(1)')
        start = threading.Event()
        with patch.object(voice, 'UPLOAD_TIMEOUT', 1), concurrent.futures.ThreadPoolExecutor() as pool:
            def stalled():
                with self.connect() as connection:
                    self.start_request(connection, '/api/transcribe', 'POST', b'', True, {'Content-Length': '10'})
                    start.set()
                    return self.response(connection)
            stalled_request = pool.submit(stalled)
            self.assertTrue(start.wait(1))
            for _ in range(100):
                if self.server.voice_lock.locked():
                    break
                time.sleep(0.005)
            self.assertEqual(self.request(**{'Content-Length': '10'})[1]['code'], 'VOICE_BUSY')
            self.assertTrue(self.request(path='/api/me', method='GET')[1]['login'])
            self.assertEqual(stalled_request.result(timeout=4), (408, {'code': 'VOICE_UPLOAD_TIMEOUT', 'error': '录音上传超时，请重新录制。'}))
        self.assertFalse(self.server.voice_lock.locked())


if __name__ == '__main__':
    unittest.main()
