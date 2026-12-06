"""A small Telegram Bot API client on http.client, for the Telegram side of Agent Chat.

Not urllib: it always sends "Connection: close", and through the local Surge proxy that header gets
responses cut off mid-body (seen 2026-10-13 and 2026-11-01 in this Mac's other services). Each lane (the
long poll, sends) keeps one HTTP/1.1 connection open, tunnelled through an HTTP proxy when one is set.
The bot token is part of every request path, so neither it nor a URL ever goes into an error or a log line.
"""
import http.client
import json
import secrets
import threading
import time
from urllib.parse import urlsplit

API_HOST = 'api.telegram.org'


class TelegramError(Exception):
    """kind is 'network' (no answer), 'http' (a status without a Bot API body) or 'api' (ok: false)."""

    def __init__(self, method, kind, status=None, description='', retry_after=None):
        self.method, self.kind, self.status = method, kind, status
        self.description, self.retry_after = description or '', retry_after
        super().__init__(self.summary())

    def summary(self):
        """For logs: the method, the kind and the status, never the request."""
        return '%s %s%s%s' % (self.method, self.kind, ' %s' % self.status if self.status else '',
                               ' (%s)' % self.description[:80] if self.description else '')


def parse_proxy(url):
    """'http://127.0.0.1:1082' -> ('127.0.0.1', 1082); None or '' -> None."""
    if not url:
        return None
    parts = urlsplit(url if '://' in url else 'http://' + url)
    if parts.scheme != 'http' or not parts.hostname or parts.username or parts.password:
        raise ValueError('proxy must be http://host:port')
    return parts.hostname, parts.port or 80


def multipart(fields, files):
    """fields: {name: str}; files: {name: (filename, bytes)} -> (body, content type)."""
    boundary = 'agentchat' + secrets.token_hex(12)
    out = bytearray()
    for name, value in fields.items():
        out += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n' % (boundary, name)).encode()
        out += str(value).encode() + b'\r\n'
    for name, (filename, data) in files.items():
        safe = filename.replace('"', '').replace('\r', '').replace('\n', '') or 'file'
        out += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n' % (boundary, name, safe)).encode()
        out += data + b'\r\n'
    out += ('--%s--\r\n' % boundary).encode()
    return bytes(out), 'multipart/form-data; boundary=' + boundary


class Client:
    def __init__(self, token, proxy=None, host=API_HOST, port=443, secure=True):
        self.token, self.proxy = token, proxy
        self.host, self.port, self.secure = host, port, secure
        self.lanes = {}
        self.lanes_lock = threading.Lock()

    def _lane(self, name):
        with self.lanes_lock:
            return self.lanes.setdefault(name, {'lock': threading.Lock(), 'connection': None, 'used': 0.0})

    def _connect(self, timeout):
        if self.proxy:
            connection = (http.client.HTTPSConnection if self.secure else http.client.HTTPConnection)(
                self.proxy[0], self.proxy[1], timeout=timeout)
            connection.set_tunnel(self.host, self.port)
        else:
            connection = (http.client.HTTPSConnection if self.secure else http.client.HTTPConnection)(
                self.host, self.port, timeout=timeout)
        return connection

    def _request(self, lane, method_name, verb, path, body, headers, timeout):
        """One request on the lane's connection. A connection that sat idle may have been closed by the far end
        or the proxy; that shows as an error before any response, and the request is sent once more on a new
        connection."""
        state = self._lane(lane)
        with state['lock']:
            for attempt in (1, 2):
                connection = state['connection']
                reused = connection is not None
                if connection is None:
                    connection = state['connection'] = self._connect(timeout)
                connection.timeout = timeout
                if connection.sock is not None:
                    connection.sock.settimeout(timeout)
                try:
                    connection.request(verb, path, body=body, headers=headers)
                    response = connection.getresponse()
                    data = response.read()
                except (OSError, http.client.HTTPException) as exc:
                    connection.close()
                    state['connection'] = None
                    stale = isinstance(exc, (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError))
                    if attempt == 1 and reused and stale:
                        continue
                    raise TelegramError(method_name, 'network', type(exc).__name__) from None
                state['used'] = time.monotonic()
                if response.getheader('Connection', '').lower() == 'close':
                    connection.close()
                    state['connection'] = None
                return response.status, data
        raise AssertionError('unreachable')

    def call(self, method, params=None, *, files=None, lane='send', timeout=30):
        """The method's result; TelegramError otherwise. files: {field: (filename, bytes)}."""
        params = {key: value for key, value in (params or {}).items() if value is not None}
        if files:
            fields = {key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                      for key, value in params.items()}
            body, content_type = multipart(fields, files)
        else:
            body, content_type = json.dumps(params, ensure_ascii=False).encode(), 'application/json'
        headers = {'Content-Type': content_type, 'Content-Length': str(len(body)), 'Host': self.host}
        status, data = self._request(lane, method, 'POST', '/bot%s/%s' % (self.token, method), body, headers, timeout)
        try:
            answer = json.loads(data)
        except ValueError:
            raise TelegramError(method, 'http', status) from None
        if not isinstance(answer, dict):
            raise TelegramError(method, 'http', status)
        if not answer.get('ok'):
            retry = (answer.get('parameters') or {}).get('retry_after')
            raise TelegramError(method, 'api', answer.get('error_code') or status,
                                str(answer.get('description') or '')[:200], retry if isinstance(retry, int) else None)
        return answer.get('result')

    def download(self, file_path, limit, timeout=60):
        """A file's bytes, from getFile's file_path. Larger than limit -> TelegramError('download', 'too_large')."""
        status, data = self._request('send', 'download', 'GET', '/file/bot%s/%s' % (self.token, file_path), None,
                                     {'Host': self.host}, timeout)
        if status != 200:
            raise TelegramError('download', 'http', status)
        if len(data) > limit:
            raise TelegramError('download', 'too_large')
        return data

    def close(self):
        with self.lanes_lock:
            lanes = list(self.lanes.values())
        for state in lanes:
            connection = state['connection']
            if connection is not None:
                connection.close()
