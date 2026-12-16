"""One text-only Antigravity session per Agentschat pane, driven by Google's headless NDJSON interface."""
import hashlib
import json
import selectors
import sqlite3
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from pathlib import Path

from reply_status import excerpt

MAX_REQUEST = 128 * 1024
LOGIN = 'Antigravity 尚未登录，请在网页点「登录」或在本话题发送 /login。'
CONVERSATION = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
# Session-only policy: this initial integration doesn't give model output file or shell access.
TEXT_ONLY = json.dumps({'permissions': {'deny': [kind + '(*)' for kind in
    ('read_file', 'write_file', 'read_url', 'execute_url', 'download_url', 'command', 'unsandboxed', 'mcp')]}},
    separators=(',', ':'))


def selection_args(model, effort):
    args = ['--model', model] if model else []
    if effort:
        args.extend(['--effort', effort])
    return args


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'


def endpoint(folder, pid):
    return str(folder / f'{pid}.sock')


def request(folder, pid, action, **fields):
    data = encode({'action': action, **fields})
    if len(data) > MAX_REQUEST:
        return {'error': 'Antigravity 消息过长，请拆成几条发送。'}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(35 if action in ('select', 'new', 'logged_in') else 12 if action in ('send', 'restore') else 2)
        conn.connect(endpoint(folder, pid))
        conn.sendall(data)
        with conn.makefile('rb') as stream:
            return json.loads(stream.readline())


def terminal(text):
    # Display, never terminal control sequences. The complete answer is delivered from the JSON result.
    print(CONTROL.sub('', text.replace('\r\n', '\n')), flush=True)


def now():
    return time.time_ns() // 1_000_000


def group_signal(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass  # exited before we could signal its process group


def account(command, workspace):
    """Only a fingerprint of the signed-in identity may leave this process."""
    try:
        status = subprocess.run([*command, 'login', '--status'], cwd=workspace, input=b'', capture_output=True,
                                timeout=12, start_new_session=True,
                                env={**os.environ, 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'})
    except subprocess.TimeoutExpired:
        return None
    match = re.search(rb'Signed in as (\S+@\S+)(?:\s|$)', status.stdout + status.stderr)
    if not status.returncode and match:
        return hashlib.sha256(match[1].lower()).hexdigest()


def database_uri(path):
    # macOS: checkpointed WAL databases without sidecars need immutable=1 for read-only
    # access. Never ignore an active WAL, which can hold the latest turn or a cancellation.
    return path.as_uri() + ('?mode=ro' if Path(str(path) + '-wal').exists() else '?mode=ro&immutable=1')


def history(home, ident):
    """Verify the exact saved Antigravity cascade, never look up by title or modification time."""
    if not isinstance(ident, str) or not CONVERSATION.fullmatch(ident):
        return None
    path = home / '.gemini/antigravity-cli/conversations' / (ident + '.db')
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_uid != os.getuid():
            return None
        with closing(sqlite3.connect(database_uri(path), uri=True, timeout=.15)) as db:
            if db.execute('SELECT cascade_id FROM trajectory_meta').fetchall() != [(ident,)]:
                return None
            if not db.execute('SELECT 1 FROM steps LIMIT 1').fetchone():
                return None
        return path
    except (OSError, sqlite3.Error):
        return None


# Never stream terminal controls, tool syntax, credentials, links or an unfinished word.
PRIVATE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\[\]<>/@\x60\\]|[a-z0-9_+=.-]{20}|'
                     r'password|secret|token|bearer|api.?key|private.?key|验证码|授权码|密码|密钥|口令', re.I)


class Answer:
    """AGY 1.5.29: only typed agent_response deltas on one step of this initialized conversation."""
    def __init__(self, expected):
        self.expected = expected
        self.ident = self.index = self.result = None
        self.text = ''
        self.hidden = False

    def feed(self, event):
        if not isinstance(event, dict) or self.result is not None:
            raise ValueError('invalid event order')
        kind = event.get('event')
        if kind == 'result':
            self.result = event.get('result')
            if not isinstance(self.result, dict):
                raise ValueError('missing result')
            return ''
        if kind == 'init':
            ident = event.get('conversation_id')
            if (self.ident or not isinstance(ident, str) or not CONVERSATION.fullmatch(ident)
                    or self.expected and self.expected != ident):
                raise ValueError('wrong conversation')
            self.ident = ident
        if kind != 'step_update' or self.hidden or not self.ident:
            return None
        step = event.get('step_update')
        if not isinstance(step, dict) or step.get('step_type') != 'agent_response':
            return None
        delta, index = step.get('text_delta', ''), step.get('step_index')
        if (step.get('conversation_id') != self.ident or type(index) is not int
                or self.index not in (None, index) or not isinstance(delta, str)
                or step.get('state') not in ('ACTIVE', 'DONE') or len(self.text) + len(delta) > 16384):
            self.hidden = True
            return ''
        self.index = index
        self.text += delta
        if PRIVATE.search(self.text):
            self.hidden = True
            return ''
        stable = re.sub(r'[a-zA-Z0-9_+=.-]+$', '', self.text)
        return stable.strip()[-480:]


def stream(proc, prompt, expected, publish, timeout=180):
    """One request, two independently drained pipes; deadline includes partial lines and process exit."""
    deadline = time.monotonic() + timeout
    answer = Answer(expected)
    pending, stderr = bytearray(), bytearray()
    request = memoryview(encode({'event': 'user', 'message': {'content': prompt}}))
    with selectors.DefaultSelector() as poll:
        poll.register(proc.stdin, selectors.EVENT_WRITE)
        poll.register(proc.stdout, selectors.EVENT_READ)
        poll.register(proc.stderr, selectors.EVENT_READ)
        os.set_blocking(proc.stdin.fileno(), False)
        while poll.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired('agy', timeout)
            for key, _ in poll.select(remaining):
                pipe = key.fileobj
                if pipe == proc.stdin:
                    try:
                        request = request[os.write(key.fd, request):]
                    except BrokenPipeError:
                        request = b''
                    if not request:
                        poll.unregister(pipe)
                        pipe.close()
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    poll.unregister(pipe)
                    if pipe != proc.stdout or not pending:
                        continue
                    chunk = b'\n'
                if pipe == proc.stderr:
                    stderr.extend(chunk)
                    del stderr[:-65536]
                    continue
                pending.extend(chunk)
                while (end := pending.find(b'\n')) != -1:
                    line = pending[:end]
                    del pending[:end + 1]
                    if len(line) > 2 * 1024 * 1024:
                        raise ValueError('oversize frame')
                    if line.strip():
                        preview = answer.feed(json.loads(line))
                        if preview is not None:
                            publish(preview)
                if len(pending) > 2 * 1024 * 1024:
                    raise ValueError('oversize frame')
    code = proc.wait(timeout=max(0, deadline - time.monotonic()))
    return final_result(answer.result, stderr.decode(errors='replace'), code, expected or answer.ident)


def final_result(result, stderr, code, expected):
    if isinstance(result, dict) and code == 0 and result.get('status') == 'SUCCESS':
        ident, text = result.get('conversation_id'), result.get('response')
        if isinstance(ident, str) and CONVERSATION.fullmatch(ident) and isinstance(text, str) and text.strip():
            if expected and ident != expected:
                return None, None, 'Antigravity 返回了另一个对话，已拒绝接管。'
            return ident, text.strip(), None
        raise ValueError('success result missing conversation ID or text')
    diagnostic = (stderr + '\n' + str((result or {}).get('error', '') if isinstance(result, dict) else '')).lower()
    if any(word in diagnostic for word in ('not signed in', 'agy login', 'not authenticated', 'authentication required', 'please sign in')):
        error = LOGIN
    elif 'invalid model selection' in diagnostic:
        error = 'Antigravity 不再支持这个模型或档位，请重新选择。'
    elif any(word in diagnostic for word in ('resource_exhausted', '429', 'quota', 'rate limit')):
        error = 'Antigravity 额度不足或被限流，请点「额度」或在 Telegram 发送 /usage。'
    else:
        status = result.get('status') if isinstance(result, dict) else None
        detail = status if status in ('ERROR', 'CANCELLED', 'TIMEOUT') else f'exit={code}'
        error = f'Antigravity 未返回成功答复（{detail}）。'
    return None, None, error


class Session:
    def __init__(self, command, workspace):
        self.command, self.workspace = command, workspace
        self.lock = threading.Lock()
        self.scope = uuid.uuid4().hex
        self.model = self.effort = None
        self.conversation = self.preview = self.asked = self.last = self.proc = None
        self.working = self.cancelled = False
        self.owner = self.draft = None
        self.pending = False
        self.queue = deque()

    def dispatch(self, message):
        action = message.get('action')
        with self.lock:
            if action == 'identity':
                return {'id': self.conversation, 'owner': self.owner, 'scope': self.scope,
                        'model': self.model, 'effort': self.effort, 'working': self.working}
            if action == 'restore':
                if self.working or self.asked or self.conversation:
                    return {'error': '只能在新窗口恢复。'}
                if (not message.get('owner') or account(self.command, self.workspace) != message['owner']
                        or not history(Path.home(), message.get('id'))):
                    return {'error': '无法确认原账号或原对话，请检查登录状态。'}
                self.owner, self.conversation = message['owner'], message['id']
                self.model, self.effort = message.get('model'), message.get('effort')
                self.scope = message['scope']
                self.pending = True
                terminal('已定位原历史，等待下一条消息验证续接。')
                return {}
            if action == 'status':
                last = dict(self.last) if self.last else None
                if last and not message.get('full'):
                    last.pop('text')
                return {'scope': self.scope, 'working': self.working, 'preview': self.preview,
                        'asked': self.asked, 'last': last, 'model': self.model, 'effort': self.effort,
                        'draft': self.draft, 'pending': self.pending, 'cancelling': self.working and self.cancelled}
            if action == 'cancel':
                self.queue.clear()
                if self.working:
                    self.cancelled = True
                    self.draft = None
                    if self.proc:
                        group_signal(self.proc, signal.SIGKILL)
                return {}
            if self.working:
                prompt = message.get('text')
                if action == 'send' and isinstance(prompt, str) and prompt.strip():
                    if len(self.queue) >= 20:
                        return {'error': '排队消息过多，请等当前轮结束后再发。'}
                    self.queue.append(prompt)
                    return {'queued': len(self.queue)}
                return {'error': 'Antigravity 正在回答，请等这一轮结束。'}
            if action == 'select':
                # Validated by the server against this account's CLI. Never write global settings.
                self.model, self.effort = message['model'], message['effort']
                return {}
            if action == 'new':
                self.scope = uuid.uuid4().hex
                self.conversation = self.preview = self.asked = self.last = self.owner = None
                self.pending = False
                self.queue.clear()
                terminal('\n— 已开启新的 Antigravity 对话 —')
                return {}
            prompt = message.get('text')
            if action != 'send' or not isinstance(prompt, str) or not prompt.strip():
                return {'error': '无效的 Antigravity 操作。'}
            self.working, self.cancelled = True, False
            self.asked, self.preview = now(), excerpt(prompt)
            terminal('\n› ' + prompt.replace('\n', '\n  '))
            threading.Thread(target=self.run, args=(prompt, self.conversation), daemon=True).start()
            return {}

    def publish(self, text):
        with self.lock:
            if not self.cancelled:
                self.draft = text or None

    def run(self, prompt, conversation):
        ident = text = error = None
        try:
            owner = account(self.command, self.workspace)
            if conversation and owner != self.owner:
                error = 'Antigravity 账号已变化或无法验证，请重新登录原账号，或开启新对话。'
                return
            if self.pending and not history(Path.home(), conversation):
                error = '原对话历史无法核实，本轮没有发送。'
                return
            # No prompt in argv, no slash expansion, and an explicit conversation ID: never resume another pane.
            args = [*self.command, '--sandbox', '--mode', 'plan', '--settings', TEXT_ONLY,
                    '--disable-slash-commands', '--input-format', 'stream-json', '--output-format', 'stream-json']
            args += selection_args(self.model, self.effort)
            if conversation:
                args += ['--conversation', conversation]
            with self.lock:
                if self.cancelled:
                    return
                self.proc = proc = subprocess.Popen(args, cwd=self.workspace, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            try:
                ident, text, error = stream(proc, prompt, conversation, self.publish)
            except subprocess.TimeoutExpired:
                error = 'Antigravity 等待答复超时。'
            finally:
                if proc.poll() is None:
                    group_signal(proc, signal.SIGKILL)
                proc.wait()
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    pipe.close()
        except FileNotFoundError:
            error = '找不到 agy，请在这台 Mac 安装 Antigravity CLI。'
        except OSError as exc:
            error = f'Antigravity CLI 无法启动（errno={exc.errno}）。'
        except ValueError:
            error = 'Antigravity 返回了无法识别的结构化结果。'
        finally:
            with self.lock:
                self.proc = self.draft = None
                if self.cancelled:
                    error = 'Antigravity 本轮已取消。'
                    self.queue.clear()
                elif ident:
                    self.conversation, self.owner, self.pending = ident, owner, False
                outcome = error or text
                if outcome:
                    terminal('\n' + outcome)
                    self.last = {'id': uuid.uuid4().hex, 'at': now(), 'text': outcome, 'excerpt': excerpt(outcome),
                                 'error': bool(error)}
                if not self.cancelled and not error and self.queue:
                    next_prompt = '\n\n'.join(self.queue)
                    self.queue.clear()
                    self.asked, self.preview = now(), excerpt(next_prompt)
                    terminal('\n› ' + next_prompt.replace('\n', '\n  '))
                    threading.Thread(target=self.run, args=(next_prompt, self.conversation), daemon=True).start()
                else:
                    self.working = False


def serve(folder, command):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    workspace = folder / 'workspace'
    workspace.mkdir(mode=0o700, exist_ok=True)
    session = Session(command, workspace)
    terminal('Antigravity · 在 Agentschat 网页或 Telegram 发文字消息。')
    listen(folder, session)


def listen(folder, session):
    path = endpoint(folder, os.getpid())
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen()
        listener.settimeout(.5)
        try:
            while True:
                if session.proc and not isinstance(session, Session) and session.proc.poll() is not None:
                    break
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                with conn, conn.makefile('rb') as stream:
                    conn.settimeout(2)
                    try:
                        line = stream.readline(MAX_REQUEST + 1)
                        msg = json.loads(line) if len(line) <= MAX_REQUEST else None
                        response = session.dispatch(msg) if isinstance(msg, dict) and msg.get('action') else {'error': '无效请求。'}
                        conn.sendall(encode(response))
                    except (OSError, ValueError):
                        continue  # client disconnected or sent malformed JSON
        finally:
            if isinstance(session, Session):
                with session.lock:
                    if session.proc:
                        group_signal(session.proc, signal.SIGKILL)
            os.unlink(path)


def stop(signum, frame):
    raise SystemExit(0)


if __name__ == '__main__':
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    serve(Path(sys.argv[1]), sys.argv[2:])
