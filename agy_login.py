"""AGY's manual OAuth flow. No tmux, chat history, CLI arguments or files for the code."""
import os
import re
import secrets
import select
import shlex
import signal
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

from agy_session import group_signal

EXPIRED = '登录请求已失效，请在原会话重新点「登录」。'
PRIVATE = '不要把授权码发到聊天。请在 Agent Chat 的「登录」窗口中提交。'
LIFETIME = 300


def looks_like_code(text):
    # A Google OAuth code or callback accidentally pasted into the chat instead of the private form.
    return bool(re.search(r'(?<![\w/])(?:4/[\w./~-]{16,}|https://antigravity\.google/\S*[?&]code=)', text))


def login_command(command, flag):
    return ['zsh', '-ic', 'exec "$@"', 'agy-login', *shlex.split(command), 'login', flag]


def signed_in(command, cwd):
    try:
        status = subprocess.run(login_command(command, '--status'), cwd=cwd, input=b'', stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, timeout=10).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('无法检查 Antigravity 登录状态，请重试。') from exc
    if status not in (0, 1):
        raise RuntimeError('无法检查 Antigravity 登录状态，请确认已安装 agy。')
    return status == 0


def read_url(stream):
    # AGY prints the URL on its own line, followed by a prompt without a newline.
    deadline = time.monotonic() + 15
    pending = b''
    while len(pending) < 16384:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([stream], [], [], left)[0]:
            break
        chunk = os.read(stream.fileno(), 4096)
        if not chunk:
            break
        pending += chunk
        for line in pending.split(b'\n')[:-1]:
            url = line.strip().decode(errors='replace')
            if not url.startswith('https://accounts.google.com/o/oauth2/auth?'):
                continue
            query = parse_qs(urlsplit(url).query)
            if (query.get('code_challenge_method') == ['S256'] and query.get('code_challenge') and query.get('state')
                    and query.get('response_type') == ['code'] and len(query.get('redirect_uri', [])) == 1
                    and query['redirect_uri'][0].startswith('https://antigravity.google/')):
                return url
    raise RuntimeError('没有收到 AGY 官方 Google 授权链接，请重试。')


class Login:
    """One Mac account; bind the pending prompt to its authenticated browser and live pane."""
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None

    def _close(self):
        if self.timer:
            self.timer.cancel()
        if self.proc.poll() is None:
            group_signal(self.proc, signal.SIGKILL)
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc = self.owner = self.flow = self.url = None

    def expire(self, flow):
        with self.lock:
            if self.proc and self.flow == flow:
                self._close()

    def request(self, command, cwd, owner, body):
        with self.lock:
            try:
                if self.proc and (self.proc.poll() is not None or time.monotonic() >= self.deadline):
                    self._close()
                op = body.get('op')
                if op == 'start':
                    if self.proc:
                        if owner != self.owner:
                            raise RuntimeError('已有其他窗口在登录，请先在那里取消或等 5 分钟。')
                        return {'url': self.url, 'flow': self.flow}
                    if signed_in(command, cwd):
                        return {'logged_in': True}
                    self.proc = subprocess.Popen(login_command(command, '--no-browser'), cwd=cwd, stdin=subprocess.PIPE,
                                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
                    self.timer = None
                    try:
                        self.url = read_url(self.proc.stdout)
                    except (RuntimeError, OSError, ValueError):
                        self._close()
                        raise
                    self.owner, self.flow = owner, secrets.token_urlsafe(18)
                    self.deadline = time.monotonic() + LIFETIME
                    self.timer = threading.Timer(LIFETIME, self.expire, args=(self.flow,))
                    self.timer.daemon = True
                    self.timer.start()
                    print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login link_ready=1', flush=True)
                    return {'url': self.url, 'flow': self.flow}
                if not self.proc or owner != self.owner or body.get('flow') != self.flow:
                    raise RuntimeError(EXPIRED)
                if op == 'cancel':
                    self._close()
                    return {}
                code = body.get('code')
                if op != 'finish' or not isinstance(code, str) or not re.fullmatch(r'[!-~]{1,4096}', code):
                    raise RuntimeError('请粘贴 Google 返回的一次性授权码。')
                try:
                    # Never return CLI output: it may include the code or account information.
                    output, _ = self.proc.communicate(code.encode() + b'\n', timeout=40)
                    if self.proc.returncode != 0:
                        if b'token exchange failed due to a network error' in output.lower():
                            print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login verified=0 error=exchange_network', flush=True)
                            raise RuntimeError('Mac 无法连接 Google 换取登录凭据。请检查 Mac 到 oauth2.googleapis.com 的网络或代理，恢复后重新登录。')
                        print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login verified=0 error=cli_failed', flush=True)
                        raise RuntimeError('Google 授权未完成，请重新点「登录」获取新链接。')
                    if not signed_in(command, cwd):
                        print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login verified=0 error=not_signed_in', flush=True)
                        raise RuntimeError('授权命令已结束，但 Antigravity 仍显示未登录。请检查 Mac 上的 AGY 登录状态。')
                    print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login verified=1', flush=True)
                    return {'logged_in': True}
                finally:
                    self._close()
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError('Antigravity 登录中断或超时，请重新登录。') from exc
