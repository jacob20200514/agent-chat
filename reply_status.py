"""Read completed chat replies, and whether a turn is running, from the records bound to a live CLI process.

Terminal output is for display only: renderers cannot distinguish progress text,
streaming answers and tools, and narrow panes clip status hints. If a CLI doesn't
expose a known session/format, omit the metadata instead of attributing another
pane's state to this one.
"""
import hashlib
import os
import json
import re
import sqlite3
import subprocess
import threading
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from pathlib import Path


SESSION_ID = re.compile(r'[0-9a-f-]{36}', re.I)


def millis(stamp):
    """A record's time in Unix milliseconds: CodeBuddy writes milliseconds, the others ISO 8601."""
    if type(stamp) is int:
        return stamp
    if isinstance(stamp, str):
        try:
            return int(datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp() * 1000)
        except (ValueError, OverflowError):
            pass
    return None


def reply_status(scope, reply=None):
    """reply is (id, timestamp[, excerpt[, asked[, text]]]); the excerpt is there only while no message of the
    user's follows, asked is when the user's latest message was recorded, and text is the whole reply."""
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()[:24]

    ident, stamp, answer, asked = (tuple(reply or ()) + (None,) * 4)[:4]
    status = {'scope': digest(scope), 'id': digest(f'{scope}:{ident}') if ident else None, 'at': millis(stamp)}
    if answer:
        status['excerpt'] = answer
    if millis(asked) is not None:
        status['asked_at'] = millis(asked)
    if len(reply or ()) > 4 and ident:
        status['text'] = reply[4]
    return status


def excerpt(text, limit=120):
    """The start of a reply for the session list: one line, without Markdown headings, bullets, bold, code marks
    or link targets."""
    lines = (re.sub(r'^\s*(?:#+|[-*>])\s+', '', line) for line in text.splitlines())
    flat = re.sub(r'\[([^\]]+)\]\([^)\s]+\)', r'\1', ' '.join(lines))
    return ' '.join(flat.replace('**', '').replace('`', '').split())[:limit]


def text_block(content, kind):
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get('type') == kind and (block.get('text') or '').strip()
        for block in content
    )


def block_text(content, kind):
    return '\n'.join(block.get('text') or '' for block in content if isinstance(block, dict) and block.get('type') == kind)


def codex_answer(content):
    """Codex hides its memory footer in the terminal but keeps it in the final response item."""
    text = block_text(content, 'output_text')
    body, marker, footer = text.rpartition('<oai-mem-citation>')
    if marker and footer.lstrip().startswith('<citation_entries>'):
        _, closed, rest = footer.partition('</oai-mem-citation>')
        if closed and not rest.strip():
            return body.rstrip()
    return text


def reverse_lines(path):
    """Raw lines from the end, excluding the line the agent may still be writing."""
    with path.open('rb') as log:
        pos = log.seek(0, 2)
        remainder = b''
        first = True
        while pos:
            count = min(pos, 64 * 1024)
            pos -= count
            log.seek(pos)
            remainder, *lines = (log.read(count) + remainder).split(b'\n')
            if first and lines:
                lines.pop()  # empty if the file ends in a newline, otherwise a partial record
                first = False
            if not pos and not first:
                lines.insert(0, remainder)
            yield from reversed(lines)


def reverse_records(path, needles=()):
    """JSON records from the end; with needles, only lines containing one of them are decoded."""
    for line in reverse_lines(path):
        if needles and not any(needle in line for needle in needles):
            continue
        try:
            row = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if isinstance(row, dict):
            yield row


def scan_reply(path, agent, want_asked=True):
    """The latest final reply as (id, timestamp, full text, whether a message of the user's follows it), whether
    the user has asked since, and when. Without want_asked the scan stops at the reply.
    What counts as the user asking again, as the CLI records it: Claude marks what the user typed as origin
    "human"; CodeBuddy marks slash commands, their output and ! shell input skipRun, and task notifications and
    scheduled prompts isMeta; every Codex turn, which a message of the user's starts, records task_started."""
    completed = reply = asked_at = None
    asked = False
    for row in reverse_records(path):
        kind = row.get('type')
        user = False
        if agent == 'claude':
            msg = row.get('message') or {}
            user = kind == 'user' and (row.get('origin') or {}).get('kind') == 'human'
            if (not reply and kind == 'assistant' and not any(row.get(flag) for flag in ('isSidechain', 'isMeta', 'isApiErrorMessage'))
                    and row.get('uuid') and msg.get('role') == 'assistant' and msg.get('stop_reason') == 'end_turn'
                    and text_block(msg.get('content'), 'text')):
                reply = row['uuid'], row.get('timestamp'), block_text(msg['content'], 'text'), asked
        elif agent == 'codebuddy':
            meta = row.get('providerData') or {}
            user = kind == 'message' and row.get('role') == 'user' and not meta.get('skipRun') and not meta.get('isMeta')
            # An assistant text item is completed at the end of each model call, even
            # before tools run. It is a final reply only at the end of the outer turn.
            if kind == 'turn-metrics':
                completed = row
            elif kind in ('function_call', 'function_call_result', 'reasoning', 'message'):
                if (not reply and completed and kind == 'message' and row.get('role') == 'assistant'
                        and row.get('status') == 'completed' and row.get('id')
                        and text_block(row.get('content'), 'output_text')):
                    reply = row['id'], completed.get('timestamp'), block_text(row['content'], 'output_text'), asked
                completed = None
        else:  # codex
            payload = row.get('payload') or {}
            if kind == 'event_msg':
                event = payload.get('type')
                if event == 'task_complete':
                    completed = (payload.get('turn_id'), row.get('timestamp')) if (payload.get('last_agent_message') or '').strip() else None
                elif event in ('task_started', 'turn_aborted'):
                    completed = None
                    user = event == 'task_started'
            if (not reply and completed and completed[0] and kind == 'response_item' and payload.get('type') == 'message'
                    and payload.get('role') == 'assistant' and payload.get('phase') == 'final_answer'
                    and text_block(payload.get('content'), 'output_text')):
                reply = (*completed, codex_answer(payload['content']), asked)
        if user and not asked:
            asked, asked_at = True, row.get('timestamp')
        if reply and (asked or not want_asked):
            break
    return reply, asked, asked_at


@lru_cache(maxsize=48)
def latest_reply(path, agent, modified_ns, size):
    """(id, timestamp, excerpt) of the latest final reply, then asked: when the user's latest message was recorded.
    The reply's three are None before the first reply; all is None when neither is found. The excerpt is None once
    the user has asked again (see scan_reply). When the user has not asked since the reply, the scan goes on to the
    message the reply answers: the session list shows it while a turn the user did not start runs."""
    reply, asked, asked_at = scan_reply(path, agent)
    if not reply and not asked:
        return None
    if not reply:
        return None, None, None, asked_at
    ident, stamp, text, asked_after = reply
    return ident, stamp, None if asked_after else excerpt(text), asked_at


@lru_cache(maxsize=16)
def reply_text(path, agent, modified_ns, size):
    """(id, full text) of the latest final reply, for the Telegram side; None before the first one."""
    reply = scan_reply(path, agent, want_asked=False)[0]
    return (reply[0], reply[2]) if reply else None


# Claude publishes its own presence in the session registry: 'waiting' is a permission prompt or an
# open dialog/menu, 'shell' is idle with background shell tasks. Unknown values fall back to the screen.
CLAUDE_WORKING = {'busy': True, 'idle': False, 'waiting': False, 'shell': False}
ACTIONS = {'read': '读取', 'search': '查找', 'edit': '修改', 'run': '执行命令', 'tool': '调用工具'}


def activity(session, kind, active, done, failed, since):
    """Untrusted metadata never supplies its own label, arguments, stdout or tool name."""
    if not all(type(n) is int and 0 <= n <= 1024 for n in (active, done, failed)) or failed > done:
        return
    parts = []
    if active:
        parts.append('正在' + ACTIONS.get(kind, '调用工具') + (f'（并行 {active} 项）' if active > 1 else ''))
    if done:
        parts.append(f'已结束 {done} 步')
    if failed:
        parts.append(f'{failed} 步失败')
    if parts:
        session['activity'] = ' · '.join(parts)
    if type(since) is int and 10**12 <= since < 10**13:
        session['activity_at'] = since


class CodexTurn:
    """Count identified calls, not messages or model prose. Only keep IDs and fixed labels."""
    def __init__(self):
        self.root = self.at = None
        self.running = set()
        self.active = {}
        self.done = set()
        self.failed = set()
        self.overflow = False

    def accept(self, row):
        if not isinstance(row, dict) or not isinstance(row.get('payload'), dict):
            return
        event = row['payload']
        kind, turn = event.get('type'), event.get('turn_id')
        if row.get('type') == 'event_msg':
            if not isinstance(turn, str) or not turn:
                return
            root = turn == event.get('root_turn_id', turn)
            if kind == 'task_started':
                if root and turn != self.root:
                    self.__init__()
                    self.root = turn
                    seconds = event.get('started_at')
                    self.at = seconds * 1000 if type(seconds) is int else event.get('started_at_ms')
                if root or event.get('root_turn_id') == self.root:
                    self.running.add(turn)
            elif kind in ('task_complete', 'turn_aborted'):
                if root and turn == self.root:
                    self.__init__()
                else:
                    self.running.discard(turn)
            if not self.running or turn not in self.running or kind != 'item_completed':
                return
            item = event.get('item')
            if not isinstance(item, dict) or item.get('type') not in ('FileChange', 'CommandExecution', 'McpToolCall'):
                return
            key = item.get('id')
            failed = item.get('status') in ('failed', 'declined', 'cancelled')
        elif row.get('type') == 'response_item' and self.running and (not turn or turn in self.running):
            key = event.get('call_id')
            if kind not in ('function_call', 'custom_tool_call', 'function_call_output', 'custom_tool_call_output'):
                return
            failed = event.get('status') == 'failed'
        else:
            return
        if not isinstance(key, str) or not key or len(key) > 256 or self.overflow:
            return
        if key not in self.done and key not in self.active and len(self.active) + len(self.done) >= 1024:
            self.overflow = True
            return
        if kind in ('function_call', 'custom_tool_call'):
            if key not in self.done:
                name = event.get('name') if isinstance(event.get('name'), str) else None
                label = {'exec_command': 'run', 'shell_command': 'run', 'apply_patch': 'edit',
                         'read_file': 'read', 'search': 'search'}.get(name, 'tool')
                self.active.setdefault(key, label)
        else:
            self.active.pop(key, None)
            self.done.add(key)
            if failed:
                self.failed.add(key)

    def publish(self, session):
        if self.running and not self.overflow:
            activity(session, next(reversed(self.active.values()), None), len(self.active),
                     len(self.done), len(self.failed), self.at)


codex_turns = {}
turn_lock = threading.Lock()


def codex_turn_open(path, size, session=None):
    """Incrementally consume complete lines. Web, badge and Telegram can poll the same rollout concurrently."""
    with turn_lock:
        info = path.stat()
        size = info.st_size
        offset, inode, modified, turn = codex_turns.get(path, (0, None, None, None))
        if inode != info.st_ino or size < offset or size == offset and modified != info.st_mtime_ns:
            turn, offset = CodexTurn(), 0
        if size > offset:
            with path.open('rb') as log:
                if os.fstat(log.fileno()).st_ino != info.st_ino:
                    return None
                log.seek(offset)
                chunk = log.read(size - offset)
            end = chunk.rfind(b'\n') + 1
            offset += end
            for line in chunk[:end].split(b'\n'):
                if not any(token in line for token in (b'task_started', b'task_complete', b'turn_aborted',
                                                       b'item_completed', b'function_call', b'custom_tool_call')):
                    continue
                try:
                    turn.accept(json.loads(line))
                except ValueError:
                    continue
            if len(codex_turns) >= 64:
                codex_turns.clear()
            codex_turns[path] = (offset, info.st_ino, info.st_mtime_ns, turn)
        if session is not None:
            turn.publish(session)
        return bool(turn.running)


def codex_worker_pids(pid):
    # Newer Codex TUIs run a private app-server child without a controlling tty.
    try:
        result = subprocess.run(['ps', '-axo', 'pid=,ppid=,comm='], capture_output=True, text=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return [pid]
    parents = {str(pid)}
    for line in result.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[1] == str(pid) and fields[0].isdigit() and Path(fields[2]).name == 'codex':
            parents.add(fields[0])
    return [int(p) for p in sorted(parents)]


def read_codex_database(path):
    """Codex keeps its databases in WAL mode but may open one only briefly (0.172 does so with state_5.sqlite).
    After the last close SQLite removes the -wal/-shm files, and a read-only connection cannot recreate them, so
    opening fails with "unable to open database file". Without a -wal file every committed row is in the main
    file, which is then read as an immutable snapshot."""
    mode = 'mode=ro' if path.with_name(path.name + '-wal').exists() else 'immutable=1'
    return closing(sqlite3.connect(f'{path.as_uri()}?{mode}', uri=True, timeout=.1))


def codex_open_file(root, state, pids):
    """Some CLI launches write no thread logs. Require exactly one open, indexed main rollout."""
    try:
        result = subprocess.run(['/usr/sbin/lsof', '-nP', '-p', ','.join(map(str, pids)), '-Fn'],
                                capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None, None
    paths = {Path(line[1:]) for line in result.stdout.splitlines() if line.startswith('n') and line.endswith('.jsonl')
             and Path(line[1:]).name.startswith('rollout-')}
    if result.returncode or len(paths) != 1:
        return None, None
    path = paths.pop()
    if not path.is_relative_to(root / 'sessions') or path.resolve() != path:
        return None, None
    with read_codex_database(state) as db:
        rows = db.execute("SELECT id FROM threads WHERE rollout_path = ? AND source = 'cli'", (str(path),)).fetchall()
    if len(rows) == 1 and path.name.endswith(f'-{rows[0][0]}.jsonl'):
        return rows[0][0], path
    return None, None


def bound_codex_transcript(root, pid, started):
    """Resolve the CLI's top-level thread from the Codex process's own log records."""
    def database(prefix):
        paths = [p for p in root.glob(f'{prefix}_*.sqlite') if p.stem.split('_')[-1].isdigit()]
        return max(paths, key=lambda p: int(p.stem.split('_')[-1]), default=None)

    logs, state = database('logs'), database('state')
    if not logs or not state:
        return None, None
    pids = codex_worker_pids(pid)
    process_filter = ' OR '.join('process_uuid GLOB ?' for _ in pids)
    # A thread the user left with /new, /clear or /resume is shut down about a minute later, and the shutdown is
    # logged under that thread, so it was the latest again and the page and Telegram went back to the old
    # conversation (0.172, 2026-12-07). A thread whose last record is its shutdown is not the one on screen;
    # one resumed after it has later records.
    with read_codex_database(logs) as db:
        candidates = db.execute(f'''SELECT thread_id FROM logs WHERE ts >= ? AND thread_id IS NOT NULL
          AND ({process_filter}) GROUP BY thread_id
          HAVING max(id) > coalesce(max(CASE WHEN target = 'codex_core::session::handlers' AND (feedback_log_body
            LIKE '%op.dispatch.shutdown%' OR feedback_log_body LIKE '%Agent loop exited%') THEN id END), 0)
          ORDER BY max(id) DESC''',
                                (started, *(f'pid:{p}:*' for p in pids))).fetchall()
    if not candidates:
        # A meaningful shutdown log must never be bypassed with a lingering descriptor.
        with read_codex_database(logs) as db:
            if not db.execute('SELECT 1 FROM logs LIMIT 1').fetchone():
                return codex_open_file(root, state, pids)
        return None, None
    with read_codex_database(state) as db:
        has_originator = any(row[1] == 'originator' for row in db.execute('PRAGMA table_info(threads)'))
        source = "source = 'cli'"
        if has_originator:
            source += " OR (source = 'vscode' AND originator = 'codex-tui')"
        for (thread,) in candidates:
            row = db.execute(f'SELECT rollout_path FROM threads WHERE id = ? AND ({source})', (thread,)).fetchone()
            if not row:
                continue
            path = Path(row[0]).resolve()
            if path.is_relative_to((root / 'sessions').resolve()) and path.name.endswith(f'-{thread}.jsonl'):
                return thread, path
    return None, None


codebuddy_traces = {}


def codebuddy_conversation(folder, started):
    """The conversation a CodeBuddy process is in now, or None before its first traced turn. Its registry keeps
    the session the process started with: /clear starts another transcript and leaves the registry as it was
    (2.187, 2026-12-07; Telegram then read the old transcript and reported every later turn as one without a
    reply). Each turn the process runs is traced under traces/<pid>, and the main conversation trace names the
    session. The folder only gains files, so each call reads just the first line of trace files it has not seen."""
    try:
        listed = folder.stat().st_mtime_ns
    except FileNotFoundError:
        return None
    known, latest, stamp = codebuddy_traces.get(folder, ({}, None, None))
    if stamp == listed:
        return latest
    known, complete = dict(known), True  # other threads may be reading the cached one
    for path in folder.glob('trace_*.jsonl'):
        if path.name in known:
            continue
        with path.open('rb') as trace:
            line = trace.readline()
        if not line.endswith(b'\n'):
            complete = False  # created but its first record not written yet: read it again next call
            continue
        try:
            record = json.loads(line).get('trace')
        except (UnicodeError, ValueError, AttributeError):
            record = None
        role = record.get('agent') if isinstance(record, dict) else None
        main = isinstance(role, dict) and role.get('kind') == 'main' and role.get('purpose') == 'conversation'
        known[path.name] = (millis(record.get('startedAt')), role.get('sessionId')) if main else None
    # A trace from before this process started belongs to an earlier process that had the same pid.
    turns = [turn for turn in known.values() if turn and turn[0] and turn[0] >= started * 1000
             and isinstance(turn[1], str) and SESSION_ID.fullmatch(turn[1])]
    latest = max(turns)[1] if turns else None
    if len(codebuddy_traces) >= 64:
        codebuddy_traces.clear()
    codebuddy_traces[folder] = (known, latest, listed if complete else None)
    return latest


def native_status(agent, process, home, full=False, *, activity_target=None):
    """(reply status, whether a turn is running) for the CLI process; either is None when not exposed.
    CodeBuddy's turn state is not read from its transcript: an interrupted turn writes no end record.
    With full, the status also carries the reply's whole text (the Telegram side sends it; the page never)."""
    if not process:
        return None, None
    pid, started = process
    root = home / f'.{agent}'
    try:
        working = None
        if agent == 'codex':
            session, path = bound_codex_transcript(root, pid, started)
        else:
            registry = json.loads((root / 'sessions' / f'{pid}.json').read_text(encoding='utf-8'))
            session = registry.get('sessionId', '')
            if (registry.get('pid') != pid or registry.get('kind') not in (None, 'interactive')
                    or not SESSION_ID.fullmatch(session) or registry.get('startedAt', 0) / 1000 < started):
                return None, None
            if agent == 'claude':
                working = CLAUDE_WORKING.get(registry.get('status'))
            else:
                session = codebuddy_conversation(root / 'traces' / str(pid), started) or session
            matches = list((root / 'projects').glob(f'*/{session}.jsonl'))
            if len(matches) > 1:
                return None, working
            path = matches[0] if matches else None
        if not session:
            return None, None
        reply = None
        if path is not None:
            try:
                info = path.stat()
                reply = latest_reply(path, agent, info.st_mtime_ns, info.st_size)
                if full and reply and reply[0]:
                    whole = reply_text(path, agent, info.st_mtime_ns, info.st_size)
                    if whole and whole[0] == reply[0]:
                        reply = (*reply, whole[1])
                if agent == 'codex':
                    working = codex_turn_open(path, info.st_size, activity_target)
            except FileNotFoundError:
                pass  # Session is live but has not created its transcript yet.
        return reply_status(f'{agent}:{session}', reply), working
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, AttributeError):
        return None, None
