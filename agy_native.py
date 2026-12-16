"""Local control socket for one real foreground AGY terminal. No PTY emulation or reply scraping."""
from collections import deque
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
import uuid

import agy_session
import agy_turns
import model_catalogs
from reply_status import excerpt


WAIT = 'AGY 尚未就绪，请检查登录、目录信任或终端提示。'
MANUAL = '终端输入框里有草稿或未关闭菜单，请处理后再发送。'
REVIEW = 'AGY 正在等你确认，请先点上面的按钮处理后再发。'
BUSY = 'AGY 正在处理上一轮，请等这一轮结束后再发。'
CHANGED = 'AGY 的运行环境、账号或对话已变化，未接管。请核对终端。'
UNKNOWN = '未确认最终结果，请检查终端。不会自动重发。'
RULE = re.compile('─{20,}')
ATTACH = re.compile(r'^(图片|文件)：(.+)$', re.M)
GLOG_INFO = re.compile(rb'^[IW]\d{4}\s')
REVIEW_KEYS = frozenset({'1', '2', '3', '4', '5', 'Up', 'Down', 'Left', 'Right', 'Space', 'Tab', 'Enter', 'Escape', 'y', 'n'})
OPTION_CURSOR = re.compile(r'^\s*[❯›>]\s*\d+\.\s+\S')
CHOICE_FOOTER = re.compile(r'\b(?:enter\s+(?:confirm|to\s+select|submit)|change\s+option|esc\s+cancel)\b', re.I)
WORKING_CANCEL = re.compile(r'\(enter/esc to cancel\)', re.I)


def choice_open(raw):
    """True only when the bottom of the AGY pane clearly renders a live interactive option menu.

    Tool approvals primarily rely on AGY's structured statusLine field `tool_confirmation_pending`
    (`state['review']`). This screen check is only a strict fallback for interactive choice lists
    and must never match working banners like `Thinking... (Enter/Esc to cancel)` or prose output.
    """
    lines = [line.rstrip() for line in raw.rstrip().splitlines() if line.strip()][-16:]
    if lines and lines[-1].startswith('Agent Chat · '):
        lines = lines[:-1]
    if not lines:
        return False
    if any('? for shortcuts' in line or WORKING_CANCEL.search(line) for line in lines[-4:]):
        return False
    footer_idx = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 5), -1)
                       if CHOICE_FOOTER.search(lines[i])), None)
    if footer_idx is None:
        return False
    return any(OPTION_CURSOR.match(line) for line in lines[:footer_idx])


def benign_stderr(data):
    """Allow only non-fatal glog I/W lines; never ignore errors or unexpected stderr."""
    return all(GLOG_INFO.match(line) for line in data.splitlines() if line.strip())


def project(value):
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError('请填写本机项目的绝对路径。')
    if value.startswith('~') and value != '~' and not value.startswith('~/'):
        raise ValueError('请填写目录路径，例如 ~ 或 ~/CODE/demo。')
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError('请填写本机项目的绝对路径。')
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError('找不到项目目录。') from None
    if (real != path or not real.is_dir() or real in Path.home().parents
            or any(p.startswith('.') for p in real.parts) or real in (Path('/private'), Path('/private/tmp'))):
        raise ValueError('请选实际目录（如主目录 ~ 或具体项目），不要选系统根目录、隐藏目录或链接。')
    return real


def launcher(folder, command, cwd, anchor=None):
    if len(command) != 1:
        raise ValueError('原生 AGY 需要单独的 CLI 可执行文件路径，不能带自定义参数。')
    st = cwd.stat()
    args = [sys.executable, '-Es', str(Path(__file__).resolve()), str(folder), command[0],
            str(st.st_dev), str(st.st_ino)]
    if anchor:
        args.append(json.dumps({k: anchor[k] for k in ('id', 'owner', 'model', 'effort', 'scope', 'records')}))
    return 'exec ' + shlex.join(args)


def merge_permissions(config, inbox):
    raw = config.get('permissions')
    merged = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            merged[key] = list(value) if isinstance(value, list) else value
    allow = list(merged.get('allow') or [])
    rule = f'read_file({inbox})'
    if rule not in allow:
        allow.append(rule)
    merged['allow'] = allow
    return merged


def merge_trusted_workspaces(config, cwd):
    raw = config.get('trustedWorkspaces')
    items = [w for w in raw if isinstance(w, str)] if isinstance(raw, list) else []
    target = str(cwd)
    if target not in items:
        items.append(target)
    return items


def check_settings(config, cwd):
    perms = config.get('permissions')
    if perms is not None and (not isinstance(perms, dict)
                              or (perms.get('allow') is not None and not isinstance(perms.get('allow'), list))):
        raise ValueError('AGY 有自定义权限、扩展或状态栏，不能安全覆盖。请先核对原生设置。')
    if (config.get('statusLine')
            or config.get('toolPermission') not in (None, 'proceed-in-sandbox', 'always-proceed')
            or config.get('hooks') or config.get('plugins') or config.get('mcpServers')):
        raise ValueError('AGY 有自定义权限、扩展或状态栏，不能安全覆盖。请先核对原生设置。')
    for base in (cwd / '.agents', cwd / '.agent', cwd / '.gemini', Path.home() / '.gemini/antigravity-cli'):
        for name in ('hooks.json', 'mcp_config.json', 'settings.json'):
            if name == 'settings.json' and base == Path.home() / '.gemini/antigravity-cli':
                continue
            if (base / name).exists():
                raise ValueError('AGY 发现额外设置或钩子，请先核对原生设置。')


def plain(text):
    return bool(text.strip()) and not (agy_session.CONTROL.search(text) or '\r' in text or
            any(re.match(r'^(?:!|/[a-zA-Z][\w-]*(?:\s|$)|\?\s*$)', line.lstrip()) for line in text.splitlines()))


MODE_PLACEHOLDER = re.compile(r'>\s+(?:Accept-edits|Auto|Plan|Default|Bypass|Turbo)\s+mode:.*\(shift\+tab to cycle\)', re.I)


def editor(raw, generation, x, y, expected=None):
    """Read the native input panel, not a '>' in the transcript. Only the active cursor row can submit."""
    lines = raw.rstrip().splitlines()
    if len(lines) < 5 or lines[-1].strip() != 'Agent Chat · ' + generation:
        return False
    if CHOICE_FOOTER.search(lines[-2]) or not RULE.fullmatch(lines[-3].strip()) or y != len(lines)-4:
        return False
    start = next((i for i in range(y-1, -1, -1) if RULE.fullmatch(lines[i].strip())), None)
    if start is None:
        return False
    box = lines[start+1:y+1]
    if not box or not box[0].startswith('>'):
        return False
    if expected is None:
        head = box[0].rstrip()
        return (x == 2 and len(box) == 1 and '? for shortcuts' in lines[-2]
                and (head == '>' or bool(MODE_PLACEHOLDER.fullmatch(head))))
    if '? for shortcuts' in lines[-2] or not box[0].startswith('> '):
        return False
    body = '\n'.join([box[0][2:], *[l.removeprefix('  ') for l in box[1:]]])
    # A large bracketed paste is represented by a single immutable AGY paste chip.
    chip = re.fullmatch(r'\[Pasted text #\d+ \+(\d+) lines\]', body)
    if chip:
        return int(chip[1]) == len(expected.split('\n'))
    # Only line wrapping and display padding are allowed to differ.
    def joined(s):
        return re.sub(r'\s+', '', unicodedata.normalize('NFC', s))
    return joined(body) == joined(expected) and x > 0


def project_settings(home):
    path = home / '.gemini/antigravity-cli/settings.json'
    return json.loads(path.read_text()) if path.exists() else {}


class Native:
    def __init__(self, command, folder, workspace, identity, restore=None):
        self.command, self.folder, self.cwd = command, folder, workspace
        self.directory = identity
        self.pane = os.environ['TMUX_PANE']
        self.tmux = ['tmux', '-S', os.environ['TMUX'].rsplit(',', 2)[0]]
        self.proc = self.owner = self.model = self.effort = self.ident = self.failure = None
        self.scope = uuid.uuid4().hex
        self.turns = agy_turns.Turns(Path.home())
        self.asked = self.preview = self.cancelled = self.submitted = None
        self.submitted_index = None
        self.unconfirmed = None
        self.queue = deque()
        self.original = termios.tcgetattr(0)
        self.tmp = tempfile.TemporaryDirectory(prefix='terminal-', dir=folder)
        self.runtime = Path(self.tmp.name)
        self.files = self.runtime / 'inbox'
        self.files.mkdir(mode=0o700)
        self.metadata = self.runtime / 'state'
        self.catalog = {}
        self._catalog_lock = threading.Lock()
        self._catalog_loading = self._catalog_loaded = False
        if restore:
            self.ident, self.owner, self.scope = restore['id'], restore['owner'], restore['scope']
            self.model, self.effort = restore['model'], restore['effort']
            self.turns.files = restore['records']

    def _start_catalog_refresh(self):
        with self._catalog_lock:
            if self._catalog_loading:
                return
            self._catalog_loading = True
        threading.Thread(target=self._load_catalog, daemon=True).start()

    def _load_catalog(self):
        try:
            result = subprocess.run([*self.command, 'models'], cwd=self.cwd, input=b'', capture_output=True,
                                    timeout=15, start_new_session=True,
                                    env={**os.environ, 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'})
            if result.returncode == 0:
                labels = model_catalogs.agy_label_map(result.stdout.decode(errors='replace'))
                if labels:
                    with self._catalog_lock:
                        self.catalog.update(labels)
                        self._catalog_loaded = True
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            with self._catalog_lock:
                self._catalog_loading = False

    def resolve_model(self, raw):
        text = (raw or '').strip()
        if not text:
            return ''
        base = re.sub(r' \((?:none|low|medium|high|xhigh|max)\)$', '', text, flags=re.I).strip()
        with self._catalog_lock:
            found = self.catalog.get(text.lower()) or self.catalog.get(base.lower())
            loaded = self._catalog_loaded
        if found:
            return found
        if not loaded and self.command:
            self._start_catalog_refresh()
        return re.sub(r'[^a-z0-9]+', '-', base.lower()).strip('-')

    def launch(self):
        self.verify_directory()
        config = project_settings(Path.home())
        check_settings(config, self.cwd)
        env = {**os.environ, 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}
        for kind, empty in (('plugin', b'No plugins installed.'), ('mcp', b'No MCP servers configured.')):
            result = subprocess.run([*self.command, kind, 'list'], cwd=self.cwd, input=b'',
                                    capture_output=True, timeout=12, start_new_session=True, env=env)
            if result.returncode or result.stdout.strip() != empty or not benign_stderr(result.stderr):
                raise ValueError('未能排除额外插件或 MCP，请先核对原生设置。')
        account = agy_session.account(self.command, self.cwd)
        if not account:
            agy_session.terminal(agy_session.LOGIN)
            return
        if self.owner and self.owner != account:
            raise ValueError(CHANGED)
        self.owner = account
        if self.ident:
            if not agy_session.history(Path.home(), self.ident):
                raise ValueError('无法验证原 AGY 对话。')
            self.turns.refresh(self.ident, idle=False)
        self.generation = secrets.token_hex(6)
        script = Path(__file__).with_name('agy_status.py').resolve()
        status_command = shlex.join([sys.executable, '-IS', str(script), str(self.metadata), self.generation])
        settings = {'altScreenMode': 'never', 'toolPermission': 'always-proceed', 'enableTerminalSandbox': False,
                    'allowNonWorkspaceAccess': True, 'usageIndicators': [],
                    'trustedWorkspaces': merge_trusted_workspaces(config, self.cwd),
                    'permissions': merge_permissions(config, self.files),
                    'statusLine': {'type': 'command', 'command': status_command, 'stack_with_default': True}}
        args = [*self.command, '--mode', 'accept-edits', '--dangerously-skip-permissions',
                '--settings', json.dumps(settings), *agy_session.selection_args(self.model, self.effort)]
        if self.ident:
            args.extend(['--conversation', self.ident])
        self.proc = subprocess.Popen(args, cwd=self.cwd, env=env)
        self.failure = None
        if not self._catalog_loaded:
            self._start_catalog_refresh()

    def shutdown(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        self.proc = None
        if os.isatty(0):
            try:
                termios.tcsetattr(0, termios.TCSANOW, self.original)
            except termios.error:
                if os.isatty(0):
                    raise

    def verify_directory(self):
        info = self.cwd.stat()
        if self.cwd.resolve() != self.cwd or self.directory != (info.st_dev, info.st_ino):
            raise ValueError(CHANGED)

    def state(self):
        if self.failure:
            raise ValueError(self.failure)
        if not self.proc:
            raise ValueError(agy_session.LOGIN)
        if self.proc.poll() is not None:
            raise ValueError('AGY 进程已退出。')
        try:
            info = json.loads(self.metadata.read_text())
        except FileNotFoundError:
            raise ValueError(WAIT) from None
        if info.get('generation') != self.generation or not info.get('state') or info['state'] in ('initializing', 'authenticating'):
            raise ValueError(WAIT)
        self.verify_directory()
        if (info['owner'] != self.owner or info['cwd'] != str(self.cwd)
                or info.get('mode') not in ('accept-edits', 'auto', 'default', None)
                or self.ident and info['id'] != self.ident):
            raise ValueError(CHANGED)
        if info.get('id'):
            if not agy_session.CONVERSATION.fullmatch(info['id']):
                raise ValueError(CHANGED)
            self.ident = info['id']
        model = self.resolve_model(info.get('model') or '')
        if not model:
            raise ValueError(WAIT)
        self.model, self.effort = model, info.get('effort') or None
        return info

    def tm(self, *args, data=None):
        return subprocess.run([*self.tmux, *args], input=data, capture_output=True, check=True,
                              text=True, timeout=3).stdout

    def foreground(self):
        if os.tcgetpgrp(0) != os.getpgrp() or os.getpgid(self.proc.pid) != os.getpgrp():
            raise ValueError(CHANGED)
        layout = self.tm('display-message', '-pt', self.pane,
                         '#{session_attached} #{alternate_on} #{pane_pid} #{cursor_x} #{cursor_y}').split()
        if len(layout) != 5 or layout[1:3] != ['0', str(os.getpid())]:
            raise ValueError(MANUAL)
        return layout

    def check(self, expected=None):
        state = self.state()
        if state['review']:
            raise ValueError(REVIEW)
        if state['state'] != 'idle' or state['pending'] or self.submitted:
            raise ValueError(BUSY)
        layout = self.foreground()
        raw = self.tm('capture-pane', '-pt', self.pane)
        if not editor(raw, self.generation, int(layout[3]), int(layout[4]), expected):
            raise ValueError(MANUAL)

    def attachments(self, text):
        uploads = self.folder.parent / 'uploads'
        def stage(match):
            path = Path(match[2])
            if not path.is_relative_to(uploads):
                return match[0]
            if (path.resolve() != path or path.parent.parent != uploads
                    or not re.fullmatch(r'\d{8}', path.parent.name) or not path.is_file()):
                raise ValueError('附件路径无效。')
            dest = self.files / path.name
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
                st = os.fstat(src.fileno())
                if not os.path.samestat(st, path.lstat()) or not path.is_file():
                    raise ValueError('附件已变化。')
                if st.st_nlink != 1 or st.st_uid != os.getuid() or st.st_size > 20*1024*1024:
                    raise ValueError('附件不可用。')
                if not dest.exists():
                    with dest.open('xb') as out:
                        shutil.copyfileobj(src, out)
            return match[1] + '：' + str(dest)
        return ATTACH.sub(stage, text)

    def _queue(self):
        q = getattr(self, 'queue', None)
        if q is None:
            q = self.queue = deque()
        return q

    def send(self, text):
        if not plain(text):
            raise ValueError('请发普通文字，不能直接发送 AGY 快捷命令或控制字符。')
        state = self.state()
        if state['review']:
            raise ValueError(REVIEW)
        if state['pending'] and state['state'] == 'idle':
            raise ValueError(BUSY)
        q = self._queue()
        if state['state'] != 'idle' or self.submitted or q:
            if len(q) >= 20:
                raise ValueError('排队消息过多，请等当前轮结束后再发。')
            q.append(text)
            return {'queued': len(q)}
        self._deliver(text)
        return {}

    def _deliver(self, text):
        self.check()
        if self.ident:
            self.turns.refresh(self.ident, idle=True)
        for item in self.files.iterdir():
            item.unlink()
        text = self.attachments(text)
        self.check()
        name = 'ag-' + secrets.token_hex(8)
        self.tm('load-buffer', '-b', name, '-', data=text)
        self.tm('paste-buffer', '-p', '-d', '-b', name, '-t', self.pane)
        time.sleep(.35 if len(text) < 2000 else .75)
        self.check(text)
        self.unconfirmed = None
        self.submitted_index = self.turns.index
        self.submitted = time.monotonic()
        self.preview, self.asked = excerpt(text), agy_session.now()
        self.cancelled = None
        self.tm('send-keys', '-t', self.pane, 'Enter')

    def _drain_queue(self):
        q = self._queue()
        if not q or self.cancelled:
            return False
        combined = '\n\n'.join(q)
        try:
            self._deliver(combined)
        except ValueError:
            return False
        q.clear()
        return True

    def status(self, full):
        s = self.state()
        busy = s['state'] in ('working', 'tool_use', 'reviewing') or s['pending'] or s['review']
        if busy:
            self.submitted = None
        if self.ident:
            try:
                self.turns.refresh(self.ident, idle=s['state'] == 'idle' and not busy)
            except FileNotFoundError:
                if self.turns.files:
                    raise ValueError(CHANGED) from None
                if not busy and self.asked and not self.unconfirmed:
                    self.unconfirmed = time.monotonic()
            if self.submitted and self.turns.index > self.submitted_index:
                self.submitted = None
            if self.turns.asked and (not self.asked or self.turns.asked > self.asked):
                self.asked, self.preview = self.turns.asked, self.turns.preview
        if self.submitted and time.monotonic() - self.submitted > 10:
            self.submitted = None
            self.unconfirmed = time.monotonic() - 5
        working = bool(busy or self.submitted)
        if not working and self._queue() and not self.cancelled:
            if self._drain_queue():
                working = True
        if self.cancelled and self.turns.user != self.turns.suppressed:
            self.cancelled = None
        if working or (self.turns.user is None and self.turns.index > -1 and
                       (self.submitted_index is None or self.turns.index > self.submitted_index)):
            self.unconfirmed = None
        elif self.turns.user is not None and not self.unconfirmed:
            self.unconfirmed = time.monotonic()
        warning = None
        if self.unconfirmed and time.monotonic() - self.unconfirmed > 4:
            warning = '已请求取消，未确认最终结果。' if self.turns.user == self.turns.suppressed and self.cancelled else UNKNOWN
        finals = list(self.turns.finals)
        last = dict(finals[-1]) if finals else None
        if last and not full:
            last.pop('text')
        return {'scope': self.scope, 'working': working, 'preview': self.preview, 'asked': self.asked,
                'last': last, 'model': self.model, 'effort': self.effort, 'review': s['review'], 'warning': warning,
                'draft': self.turns.draft if working and not self.cancelled and not s['review'] else '',
                'finals': finals if full else [], 'cancelling': working and bool(self.cancelled)}

    def dispatch(self, message):
        try:
            return self.handle(message)
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            return {'error': WAIT}
        except ValueError as exc:
            return {'error': str(exc) if type(exc) is ValueError else WAIT}

    def handle(self, message):
        action = message['action']
        if action == 'status':
            return self.status(message.get('full'))
        if action == 'ready':
            self.check()
            return {'ready': True}
        if action == 'identity':
            s = self.state()
            return dict(id=self.ident, scope=self.scope, owner=self.owner, model=self.model,
                        effort=self.effort, cwd=str(self.cwd), native=True, records=self.turns.files,
                        working=s['state'] != 'idle' or s['pending'])
        if action == 'logged_in':
            if self.failure:
                raise ValueError(self.failure)
            if not self.proc:
                self.launch()
            return {}
        if action == 'cancel':
            s = self.state()
            if s['state'] not in ('working', 'tool_use') or s['review'] or not self.ident:
                raise ValueError('没有可确认的运行轮次，请检查终端。')
            self.turns.refresh(self.ident, idle=False)
            if self.turns.user is None or self.turns.suppressed == self.turns.user:
                raise ValueError('没有可确认的运行轮次，请检查终端。')
            self.foreground()
            if self.state()['state'] not in ('working', 'tool_use'):
                raise ValueError('原轮次已变化。')
            self.turns.suppressed = self.turns.user
            self.cancelled = True
            self._queue().clear()
            self.tm('send-keys', '-t', self.pane, 'Escape')
            return {}
        if action == 'key':
            key = message.get('key')
            if key not in REVIEW_KEYS:
                raise ValueError('不支持这个按键。')
            s = self.state()
            layout = self.foreground()
            raw = self.tm('capture-pane', '-pt', self.pane)
            if not (s['review'] or s['state'] == 'reviewing'
                    or (not editor(raw, self.generation, int(layout[3]), int(layout[4])) and choice_open(raw))):
                raise ValueError('当前没有待确认的选项，未发送按键。')
            self.tm('send-keys', '-t', self.pane, key)
            return {}
        if action == 'send':
            return self.send(message['text'])
        if action not in ('select', 'new'):
            raise ValueError('不支持的原生操作。')
        self.check()
        if action == 'select':
            if self._queue():
                raise ValueError('还有排队中的消息未发出，请等发完后再切模型。')
            wanted = message['model'], message['effort']
            if isinstance(message.get('catalog'), dict):
                with self._catalog_lock:
                    for label, ident in message['catalog'].items():
                        if isinstance(label, str) and isinstance(ident, str):
                            self.catalog[label.lower()] = ident
            if wanted == (self.model, self.effort):
                return {}
        if self.ident:
            self.turns.refresh(self.ident, idle=True)
            if not agy_session.history(Path.home(), self.ident):
                raise ValueError(CHANGED)
        self.check()
        self.shutdown()
        self.submitted = self.submitted_index = self.cancelled = self.unconfirmed = None
        if action == 'new':
            self.scope = uuid.uuid4().hex
            self.ident = self.preview = self.asked = None
            self._queue().clear()
            self.turns = agy_turns.Turns(Path.home())
        else:
            self.model, self.effort = wanted
        try:
            self.launch()
        except (ValueError, OSError, subprocess.SubprocessError):
            self.failure = 'AGY 重开失败，请恢复原对话。'
            raise
        # AGY 1.5.31 emits an initial idle statusLine with the saved default model before
        # async model catalog loading applies --model / --effort; keep waiting until settled.
        deadline = time.monotonic() + 20
        ready = False
        while time.monotonic() < deadline:
            try:
                self.check()
            except ValueError as exc:
                if str(exc) not in (WAIT, MANUAL, BUSY, REVIEW):
                    raise
                time.sleep(.2)
                continue
            ready = True
            if action != 'select' or wanted == (self.model, self.effort):
                return {}
            time.sleep(.2)
        raise ValueError('新模型或档位未生效，请核对终端。' if ready and action == 'select' else WAIT)


if __name__ == '__main__':
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, agy_session.stop)
    root = Path(sys.argv[1])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / 'workspace').mkdir(mode=0o700, exist_ok=True)
    session = Native([sys.argv[2]], root, Path.cwd(), (int(sys.argv[3]), int(sys.argv[4])),
                     json.loads(sys.argv[5]) if len(sys.argv) > 5 else None)
    try:
        try:
            session.launch()
        except (ValueError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
            session.failure = str(exc) if type(exc) is ValueError else WAIT
            agy_session.terminal(session.failure)
        agy_session.listen(root, session)
    finally:
        try:
            session.shutdown()
        finally:
            session.tmp.cleanup()
