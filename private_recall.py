"""One read-only endpoint for the independent Pi pane hosts; lifecycle owned by personal Bridge."""
import json
import socket
import socketserver
import tempfile
import threading
from pathlib import Path

from private_index import ERRORS, directory
from private_memory import Conflict, atomic, clean, safe_file
from private_vectors import Vectors


def request(memory, action, dialog, fields, timeout):
    path = memory.root / 'recall.json'
    safe_file(path)
    endpoint = Path(json.loads(path.read_text())['socket'])
    directory(endpoint.parent)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(endpoint))
        sock.sendall(json.dumps([action, dialog, fields]).encode()+b'\n')
        with sock.makefile('rb') as f:
            return json.loads(f.readline(256*1024))


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(4)
        history = self.server.history
        try:
            action, dialog, fields = json.loads(self.rfile.readline(128*1024))
            if action=='compact':
                from private_controls import compact_ok
                data = dict(ready=compact_ok(self.server.bridge,dialog,fields))
            elif action == 'topics':
                data = history.topics(fields['prompt'], dialog)
            elif action == 'search':
                data = history.query(dict(fields, tool=True), dialog)
                if not fields.get('ref'):
                    # Keep the tool result small while allowing subsequent pages and exact reads.
                    items = data['items'][:5]
                    for row in items:
                        text = row['text']
                        row['text'] = text.encode()[:780].decode(errors='ignore')
                        row['partial'] = row['text'] != text
                    data['items'] = items
            else:
                raise Conflict('未知查询。')
        except Conflict as exc:
            data = dict(error=str(exc))
        except ERRORS as exc:
            data = dict(error='历史检索暂不可用。')
            print('AgentsBot recall: error='+type(exc).__name__, flush=True)
        try:
            self.wfile.write(json.dumps(data, ensure_ascii=False).encode()+b'\n')
        except (BrokenPipeError, ConnectionResetError):
            return  # a foreground prompt need not wait for a cold embedding process


class Endpoint(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        print('AgentsBot recall: invalid local request', flush=True)


def serve(bridge):
    history = bridge.history
    root = history.memory.root
    with tempfile.TemporaryDirectory(dir='/private/tmp', prefix='ab-read.') as tmp:
        address = tmp+'/r'
        with Endpoint(address, Handler) as endpoint:
            history.vectors = Vectors(bridge.home)
            endpoint.history = history
            endpoint.bridge = bridge
            atomic(root/'recall.json', dict(socket=address))
            threading.Thread(target=endpoint.serve_forever, daemon=True, name='assistant-recall').start()
            try:
                history.maintain(bridge.stopped)
            finally:
                endpoint.shutdown()


def match_topics(memory, dialog, prompt):
    if not prompt or len(prompt.encode())>4096 or not clean(prompt):
        return []
    try:
        response = request(memory, 'topics', dialog, dict(prompt=prompt), .15)
        return response if isinstance(response, list) else []
    except ERRORS:
        # An absent/slow index must not prevent a native request. Explicit topic selection remains live.
        return []


def tool(memory, dialog, args):
    try:
        return request(memory, 'search', dialog, args, 3.8)
    except ERRORS as exc:
        return dict(error='私人检索通道暂不可用，请稍后再查。', reason=type(exc).__name__)
