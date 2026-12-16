"""Read only the managed AGY conversation. Screen text never authorizes a reply or a file."""
import datetime
import json
import os
import re
import sqlite3
import stat
from collections import deque
from contextlib import closing
from pathlib import Path

import agy_session
import model_catalogs
from reply_status import excerpt, millis


def fields(data):
    """Length-delimited fields of one bounded AGY step. Unsupported wire shapes disable preview."""
    pos = 0

    def number():
        nonlocal pos
        n = 0
        for shift in range(0, 70, 7):
            b = data[pos]
            pos += 1
            n |= (b & 127) << shift
            if b < 128:
                return n
        raise ValueError('bad varint')

    result = {}
    while pos < len(data):
        tag, wire = divmod(number(), 8)
        if not tag or tag in result:
            raise ValueError('ambiguous field')
        if wire == 0:
            result[tag] = number()
        elif wire == 2:
            size = number()
            if size > len(data) - pos:
                raise ValueError('partial field')
            result[tag] = data[pos:pos + size]
            pos += size
        else:
            raise ValueError('unsupported wire type')
    return result


def preview(payload):
    # 1.5.29: planner field 20. Fields 1 and 8 mirrored the visible answer throughout
    # streaming and matched final JSONL. Never decode tool calls (7) or reasoning (14).
    if not isinstance(payload, bytes) or len(payload) > 65536:
        return ''
    try:
        step = fields(payload)
        if step.get(1) != 15 or step.get(4) != 8 or not isinstance(step.get(20), bytes):
            return ''
        part = fields(step[20])
        if (not isinstance(part.get(1), bytes) or part[1] != part.get(8)
                or set(part) - {1, 6, 8, 12, 14, 15}):
            return ''
        text = part[1].decode()
    except (ValueError, IndexError):
        return ''
    if len(text) > 16384 or agy_session.PRIVATE.search(text):
        return ''
    return re.sub(r'[a-zA-Z0-9_+=.-]+$', '', text).strip()[-480:]


def _pb_items(data):
    """Parse standard protobuf wire items, allowing repeated fields and 32/64-bit scalars."""
    pos, out = 0, []

    def varint():
        nonlocal pos
        n = 0
        for shift in range(0, 70, 7):
            b = data[pos]
            pos += 1
            n |= (b & 127) << shift
            if b < 128:
                return n
        raise ValueError('bad varint')

    while pos < len(data):
        tag, wire = divmod(varint(), 8)
        if not tag:
            raise ValueError('bad tag')
        if wire == 0:
            out.append((tag, varint()))
        elif wire == 1:
            if pos + 8 > len(data):
                raise ValueError('partial fixed64')
            pos += 8
        elif wire == 2:
            size = varint()
            if size > len(data) - pos:
                raise ValueError('partial field')
            out.append((tag, data[pos:pos + size]))
            pos += size
        elif wire == 5:
            if pos + 4 > len(data):
                raise ValueError('partial fixed32')
            pos += 4
        else:
            raise ValueError('unsupported wire type')
    return out


def _iso_seconds(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return int(datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp())
    except ValueError:
        return None


def _classify_error(code, status_str, reason, text):
    """Return a short, desensitized Chinese summary for any AGY error step. Never echo raw traces or payloads."""
    low = (text or '').lower()
    reason_up = (reason or '').upper()
    status_up = (status_str or '').upper()
    if reason_up == 'QUOTA_EXHAUSTED':
        return 'AGY 额度已用尽'
    if (code == 429 or 'RATE_LIMIT' in reason_up or 'CAPACITY' in reason_up
            or status_up == 'RESOURCE_EXHAUSTED' or 'too many requests' in low or 'rate limit' in low):
        return 'AGY 遇到 429 临时限流或容量繁忙（非个人额度耗尽）'
    if (code in (401, 403) or status_up in ('UNAUTHENTICATED', 'PERMISSION_DENIED')
            or any(k in low for k in ('unauthenticated', 'unauthorized', 'authentication', 'sign in', 'not signed in'))):
        return 'AGY 登录或权限校验失败（请检查 /login）'
    if code in (500, 502, 503, 504) or status_up in ('UNAVAILABLE', 'INTERNAL', 'DEADLINE_EXCEEDED'):
        return f'AGY 服务端异常（HTTP {code}）' if code else 'AGY 服务端暂时不可用或响应超时'
    if any(k in low for k in ('context length', 'token limit', 'too many tokens', 'maximum context', 'prompt is too long')):
        return 'AGY 上下文超限或输入过长'
    if any(k in low for k in ('timeout', 'timed out', 'connection reset', 'econn', 'eof', 'network', 'dns', 'broken pipe')):
        return 'AGY 网络连接中断或请求超时'
    safe_status = status_up if re.fullmatch(r'[A-Z0-9_]{2,40}', status_up) else ''
    if isinstance(code, int) and 400 <= code <= 599 and safe_status:
        return f'AGY 请求出错（{code} {safe_status}）'
    if isinstance(code, int) and 400 <= code <= 599:
        return f'AGY 请求出错（HTTP {code}）'
    if safe_status:
        return f'AGY 请求出错（{safe_status}）'
    return 'AGY 执行报错中断（具体信息请看终端）'


def _parse_error_step(meta, payload):
    """Parse any AGY step_type=17 error step into desensitized metadata."""
    top = _pb_items(payload)
    err_wrap = next((v for k, v in top if k == 24 and isinstance(v, bytes)), None)
    if not err_wrap:
        return None
    err_blob = next((v for k, v in _pb_items(err_wrap) if k == 3 and isinstance(v, bytes)), None)
    if not err_blob:
        return None
    code = None
    status_str = ''
    short_texts = []
    details = []
    for k, v in _pb_items(err_blob):
        if k == 7 and isinstance(v, int):
            code = v
        elif k in (1, 2, 9) and isinstance(v, bytes):
            try:
                short_texts.append(v.decode('utf-8'))
            except UnicodeDecodeError:
                pass
        elif k in (5, 10) and isinstance(v, bytes):
            try:
                obj = json.loads(v.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                if k == 5 and isinstance(obj.get('error'), dict):
                    err_obj = obj['error']
                    if isinstance(err_obj.get('code'), int):
                        code = code or err_obj['code']
                    if isinstance(err_obj.get('status'), str):
                        status_str = err_obj['status']
                    if isinstance(err_obj.get('message'), str):
                        short_texts.append(err_obj['message'])
                    if isinstance(err_obj.get('details'), list):
                        details.extend(d for d in err_obj['details'] if isinstance(d, dict))
                else:
                    details.append(obj)
    info = next((d for d in details if d.get('reason') == 'QUOTA_EXHAUSTED'), None)
    reason = 'QUOTA_EXHAUSTED' if info else next(
        (d.get('reason') for d in details if isinstance(d.get('reason'), str) and d.get('reason')), '')
    error_note = _classify_error(code, status_str, reason, ' '.join(short_texts))
    meta_blob = meta if isinstance(meta, bytes) else next((v for k, v in top if k == 5 and isinstance(v, bytes)), None)
    at_ms = None
    if meta_blob:
        ts_blob = next((v for k, v in _pb_items(meta_blob) if k == 1 and isinstance(v, bytes)), None)
        if ts_blob:
            secs = next((v for k, v in _pb_items(ts_blob) if k == 1 and isinstance(v, int)), None)
            if secs and secs > 0:
                at_ms = secs * 1000
    result = dict(quota=bool(info), error_note=error_note, error_at=at_ms)
    if info:
        md = info.get('metadata') if isinstance(info.get('metadata'), dict) else {}
        raw_model = md.get('model')
        result['quota_at'] = at_ms
        result['quota_model'] = model_catalogs.agy_family(raw_model) if isinstance(raw_model, str) and raw_model.strip() else None
        result['quota_reset'] = _iso_seconds(md.get('quotaResetTimeStamp'))
    return result


def _parse_quota_step(meta, payload):
    parsed = _parse_error_step(meta, payload)
    if not parsed or not parsed.get('quota'):
        return None
    return {k: parsed.get(k) for k in ('quota_at', 'quota_model', 'quota_reset')}


def terminal_error(db_path, ident):
    """Inspect only the terminal AGY step in SQLite. Returns desensitized error metadata or None."""
    try:
        with closing(sqlite3.connect(agy_session.database_uri(db_path), uri=True, timeout=.15)) as conn:
            conn.execute('PRAGMA query_only=ON')
            if conn.execute('SELECT cascade_id FROM trajectory_meta').fetchall() != [(ident,)]:
                return None
            latest = conn.execute(
                'SELECT idx, step_type, status, metadata, step_payload FROM steps ORDER BY idx DESC LIMIT 1'
            ).fetchone()
            if not latest or latest[1] != 17 or not isinstance(latest[4], bytes):
                return None
            latest_idx, _, _, meta, payload = latest
            user = conn.execute(
                'SELECT idx FROM steps WHERE step_type=14 AND idx<? ORDER BY idx DESC LIMIT 1', (latest_idx,)
            ).fetchone()
            if not user:
                return None
            user_idx = user[0]
            unfinished = bool(conn.execute(
                'SELECT 1 FROM steps WHERE idx>? AND idx<? AND status!=3 LIMIT 1', (user_idx, latest_idx)
            ).fetchone())
        parsed = _parse_error_step(meta, payload)
        if not parsed:
            return None
        fallback_ms = int(db_path.stat().st_mtime * 1000)
        if not parsed['error_at']:
            parsed['error_at'] = fallback_ms
        if parsed.get('quota') and not parsed.get('quota_at'):
            parsed['quota_at'] = parsed['error_at']
        parsed['turn'] = f'agy:{user_idx}'
        parsed['continuable'] = not unfinished
        return parsed
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
        return None


def quota_error(db_path, ident):
    """Return quota turn metadata only for a continuable QUOTA_EXHAUSTED step."""
    parsed = terminal_error(db_path, ident)
    if not parsed or not parsed.get('quota') or not parsed.get('continuable'):
        return None
    return {k: parsed.get(k) for k in ('turn', 'quota_at', 'quota_model', 'quota_reset')}


def records(home, ident):
    if not isinstance(ident, str) or not agy_session.CONVERSATION.fullmatch(ident):
        raise ValueError('bad conversation')
    # 1.5.29 can report an IDE path instead of the CLI transcript.
    root = Path(home) / '.gemini/antigravity-cli'
    log = root / 'brain' / ident / '.system_generated/logs/transcript.jsonl'
    db = root / 'conversations' / (ident + '.db')
    stamps = []
    for path in (log, db):
        info = path.lstat()
        if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1):
            raise ValueError('untrusted AGY record')
        stamps.append([info.st_dev, info.st_ino])
    return log, db, stamps


class Turns:
    def __init__(self, home):
        self.home = home
        self.finals = deque(maxlen=24)
        self.preview = self.asked = self.draft = self.user = None
        self.files = self.tail = None
        self.offset = 0
        self.index = -1
        self.suppressed = None

    def refresh(self, ident, *, idle):
        log, db, identities = records(self.home, ident)
        if self.files and self.files != identities:
            raise ValueError('AGY history changed')
        with closing(sqlite3.connect(agy_session.database_uri(db), uri=True, timeout=.15)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            if conn.execute('SELECT cascade_id FROM trajectory_meta').fetchall() != [(ident,)]:
                raise ValueError('conversation mismatch')
            self.files = identities
            latest = conn.execute('SELECT idx,step_type,status FROM steps ORDER BY idx DESC LIMIT 1').fetchone()
            self.draft = None
            with log.open('rb') as f:
                st = os.fstat(f.fileno())
                if [st.st_dev, st.st_ino] != identities[0] or st.st_size < self.offset:
                    raise ValueError('transcript changed')
                f.seek(self.offset)
                while line := f.readline(4*1024*1024):
                    if not line.endswith(b'\n'):
                        if len(line) >= 4*1024*1024:
                            raise ValueError('oversized entry')
                        return
                    entry = json.loads(line)
                    if not isinstance(entry, dict):
                        raise ValueError('invalid entry')
                    idx = entry.get('step_index')
                    if type(idx) != int or idx <= self.index:
                        raise ValueError('invalid order')
                    if not latest or idx > latest[0]:
                        return  # WAL and log publication can cross.
                    if entry.get('type') == 'USER_INPUT' and entry.get('source') == 'USER_EXPLICIT':
                        self.commit(conn, ident)
                        self.user = idx
                        self.asked = millis(entry.get('created_at'))
                        text = entry.get('content') or ''
                        if not isinstance(text, str):
                            raise ValueError('invalid user record')
                        self.preview = excerpt(text.partition('</USER_REQUEST>')[0].removeprefix('<USER_REQUEST>'))
                    self.index, self.tail = idx, entry
                    self.offset = f.tell()
            if latest and idle and latest == (self.index, 15, 3):
                self.commit(conn, ident)
            elif latest and not idle and self.user is not None and latest[1:] == (15, 8):
                raw = conn.execute('SELECT step_payload FROM steps WHERE idx=? AND step_format=0 '
                                   'AND length(step_payload)<=65536', (latest[0],)).fetchone()
                if raw:
                    self.draft = preview(raw[0])

    def commit(self, conn, ident):
        entry = self.tail
        if self.user is None or self.user == self.suppressed or not entry or self.index <= self.user:
            return
        if (entry.get('type') != 'PLANNER_RESPONSE' or entry.get('source') != 'MODEL'
                or entry.get('status') != 'DONE' or entry.get('tool_calls')):
            return
        stamp = millis(entry.get('created_at'))
        text = entry.get('content')
        if not stamp or not isinstance(text, str) or not text.strip():
            return
        if conn.execute('SELECT step_type,status,error_details FROM steps WHERE idx=?',
                        (self.index,)).fetchone() != (15, 3, None):
            return
        if conn.execute('SELECT step_type,status FROM steps WHERE idx=?', (self.user,)).fetchone() != (14, 3):
            return
        self.finals.append(dict(id=f'{ident}:{self.user}:{self.index}', text=text, at=stamp,
                                excerpt=excerpt(text), error=False))
        self.user = None
