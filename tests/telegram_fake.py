"""A local stand-in for the Telegram Bot API (plain HTTP), for the bridge tests."""
import json
import re
import threading
import time
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = '123456:' + 'A' * 35


class FakeTelegram:
    def __init__(self, bot_id=1):
        self.bot_id = bot_id
        self.lock = threading.Condition()
        self.updates = []
        self.calls = []          # (method, params) in order
        self.files = {}          # file_path -> bytes
        self.fail = {}           # method -> list of (status, description) to answer with, one per call
        self.next_id = 1000
        self.next_update = 1
        self.next_topic = 500
        self.has_topics = True
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def answer(self, status, body, content_type='application/json'):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                match = re.fullmatch(r'/file/bot([^/]+)/(.+)', self.path)
                if not match or match.group(1) != TOKEN or match.group(2) not in fake.files:
                    return self.answer(404, b'not found', 'text/plain')
                return self.answer(200, fake.files[match.group(2)], 'application/octet-stream')

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                match = re.fullmatch(r'/bot([^/]+)/(\w+)', self.path)
                if not match or match.group(1) != TOKEN:
                    return self.answer(401, {'ok': False, 'error_code': 401, 'description': 'Unauthorized'})
                method = match.group(2)
                if self.headers.get('Content-Type', '').startswith('multipart/'):
                    params = fake.parse_multipart(self.headers['Content-Type'], body)
                else:
                    params = json.loads(body or b'{}')
                status, result = fake.handle(method, params)
                self.answer(status, result)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def parse_multipart(content_type, body):
        message = BytesParser(policy=HTTP).parsebytes(b'Content-Type: ' + content_type.encode() + b'\r\n\r\n' + body)
        params = {}
        for part in message.iter_parts():
            name = part.get_param('name', header='content-disposition')
            filename = part.get_filename()
            data = part.get_payload(decode=True)
            params[name] = {'filename': filename, 'data': data} if filename else data.decode()
        return params

    def handle(self, method, params):
        with self.lock:
            failures = self.fail.get(method)
            if failures:
                status, description = failures.pop(0)
                self.calls.append((method + ':failed', params))
                return status, {'ok': False, 'error_code': status, 'description': description}
            if method == 'getUpdates':
                deadline = time.monotonic() + min(float(params.get('timeout', 0)), 1.0)
                offset = params.get('offset', 0)
                while not [u for u in self.updates if u['update_id'] >= offset] and time.monotonic() < deadline:
                    self.lock.wait(deadline - time.monotonic())
                return 200, {'ok': True, 'result': [u for u in self.updates if u['update_id'] >= offset]}
            self.calls.append((method, params))
            self.lock.notify_all()
            if method == 'getMe':
                return 200, {'ok': True, 'result': {'id': self.bot_id, 'is_bot': True, 'username': 'fake_bot',
                                                    'has_topics_enabled': self.has_topics}}
            if method in ('sendMessage', 'sendPhoto', 'sendDocument'):
                self.next_id += 1
                result = {'message_id': self.next_id, 'chat': {'id': params.get('chat_id'), 'type': 'private'}}
                if params.get('message_thread_id'):
                    result.update(message_thread_id=int(params['message_thread_id']), is_topic_message=True)
                return 200, {'ok': True, 'result': result}
            if method == 'createForumTopic':
                self.next_topic += 1
                return 200, {'ok': True, 'result': {'message_thread_id': self.next_topic, 'name': params['name']}}
            if method == 'getFile':
                return 200, {'ok': True, 'result': {'file_id': params['file_id'], 'file_path': 'files/' + params['file_id']}}
            return 200, {'ok': True, 'result': True}

    # ---- test helpers ----

    def push(self, update):
        with self.lock:
            update['update_id'] = self.next_update
            self.next_update += 1
            self.updates.append(update)
            self.lock.notify_all()

    def message(self, text=None, *, thread=None, user=42, chat=None, **fields):
        with self.lock:
            self.next_id += 1
            message_id = self.next_id
        message = {'message_id': message_id, 'from': {'id': user, 'is_bot': False},
                   'chat': {'id': chat if chat is not None else user, 'type': 'private'}, 'date': int(time.time())}
        if text is not None:
            message['text'] = text
        if thread:
            message.update(message_thread_id=thread, is_topic_message=True)
        message.update(fields)
        self.push({'message': message})
        return message_id

    def press(self, data, *, thread=None, user=42, message_id=1):
        source = {'message_id': message_id, 'chat': {'id': user, 'type': 'private'}}
        if thread:
            source.update(message_thread_id=thread, is_topic_message=True)
        self.push({'callback_query': {'id': 'cb%d' % self.next_update, 'from': {'id': user}, 'message': source, 'data': data}})

    def sent(self, method=None, thread=None):
        with self.lock:
            return [p for m, p in self.calls if (method is None or m == method)
                    and (thread is None or int(p.get('message_thread_id') or 0) == thread)]

    def wait(self, predicate, timeout=20, what='condition'):
        deadline = time.monotonic() + timeout
        with self.lock:
            while True:
                found = predicate()
                if found:
                    return found
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError('timed out waiting for ' + what + '; calls: ' +
                                         json.dumps([(m, {k: v for k, v in p.items() if k != 'files'}) for m, p in self.calls[-12:]],
                                                    ensure_ascii=False, default=str)[:3000])
                self.lock.wait(min(left, 0.2))

    def buttons(self, params):
        return [b for row in (params.get('reply_markup') or {}).get('inline_keyboard', []) for b in row]
