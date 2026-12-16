"""Agent Chat's Telegram side: a private chat with one bot, where each topic is one tmux session.

The main chat (no topic) is the control panel: /new starts an agent session in a new topic, /sessions lists
running, disconnected and archived conversations. In a topic, text, pictures, files and voice messages go to that session's agent; when
the agent answers, the reply's full text comes back to the topic. The page and Telegram drive the same tmux
sessions, through the same per-session locks, so the two never interleave keys.

Only agents: a topic never types into a shell. Before every send the session must still be the one the topic
was bound to (name and creation time), with that agent in the foreground; otherwise the topic is ended.
Only the one Telegram user in DATA/telegram.json is served, in a private chat; everything else is dropped.
Nothing that can carry the bot token (request URLs) and no message text, transcript or file path is logged.
"""
import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import threading
import time
import traceback
import queue
from pathlib import Path
from urllib.parse import quote

import agy_login
from conversations import Conversations
from bot_channels import Channels, PERSONAL, ScopedHost
import native_commands
import private_actions
import history_card
import skill_card
from private_index import ERRORS as SKILL_ERRORS
from private_skills import Skills
from private_history import History
import private_health
import quota_resume
import private_recall
import private_controls
import private_inbox
import private_review
import model_catalogs
import push_badge
import reply_status
import telegram_api
import telegram_format
import voice_transcription
from topic_recovery import Recovery, Refused

CONFIG = 'telegram.json'           # {"allowed_user_id": 123, "proxy": "http://127.0.0.1:1082"}, written by hand
STATE = 'telegram-state.json'      # the bridge's own: update offset and topic bindings
STATUS = 'telegram-status.json'    # for `agentchat status`
TAILSCALE = '/Applications/Tailscale.app/Contents/MacOS/Tailscale'
KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT = 'agent-chat-telegram', 'bot'
TOKEN_SHAPE = re.compile(r'[0-9]{5,16}:[A-Za-z0-9_-]{30,64}')

POLL_SECONDS = 50
WATCH_SECONDS = 2
BATCH_QUIET = 1.2                  # consecutive messages, pictures and voice notes become one prompt
BATCH_LIMIT = 5.0
BATCH_ITEMS = 10
PROGRESS_EVERY = 15
NO_REPLY_GRACE = 6                 # seconds idle before a turn without a new reply is reported as such
REPLY_MESSAGES = 3                 # longer replies: the first three messages, then the whole reply as a .md file
REPLY_MAX_AGE = 24 * 3600 * 1000   # a reply found after a restart is sent if it is this recent
QUOTE_LIMIT = 1500
SCREEN_LINES = 40
SCREEN_SECONDS = 60
MENU_LINES = 18
AGY_MENU_LINES = 28
SEND_FILE_LIMIT = 50 * 1024 * 1024
BUTTON_SECONDS = 24 * 3600
VOICE_WAIT = 60
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024   # the Bot API's getFile limit
STARTING_SECONDS = 60      # a new session runs `zsh -ic` (the user's .zshrc) before the agent comes up
ADOPT_EVERY = 10           # how often to look for agent sessions started on the page or in a terminal
ADOPT_AFTER = 15           # ...that are this old (seconds): a session /new is still setting up is not taken
ADOPT_RETRY = 300          # a session whose topic could not be made is tried again after this
# The bottom of the pane while a CLI waits on a pick-one list: Claude/CodeBuddy "Enter to select · Esc to cancel",
# Codex's question footer "enter submit ⌃] skip". A message of the user's that starts with "1." is no menu.
MENU_FOOTER = re.compile(r'\b(?:enter|esc)\b.*\b(?:select|confirm|cancel|back|exit)\b|\benter submit\b|escape/ctrl\+c cancel', re.I)

HINT = '（来自 Telegram。要回传文件，就在答复里单独一行写 [[send-file: 绝对路径 | 说明]]。）'
HELP_MAIN = ('<b>Agent Chat</b>\n'
             '/new [昵称] 新建 Agent 会话（一个话题一个会话）\n'
             '/sessions [名称] 我的对话：运行中、待恢复和已归档\n'
             '/restart 工作和助手全部运行话题空闲后原地升级\n'
             '/usage 看 Claude、Codex、Antigravity 剩余额度\n'
             '/login 在 Antigravity 话题登录 Google\n'
             '在话题里直接说话就是发给那个 Agent；文字、语音、图片、文件都可以。')
HELP_TOPIC = ('/restart 工作和助手全部运行话题空闲后原地升级\n/commands 查看本会话支持的原生命令\n/sessions [名称] 我的对话，断开后直接发消息自动接回\n/cancel 打断（按 Esc）\n/clear 开新对话\n/screen 看终端最后 %d 行（1 分钟后自动删除）\n'
              '/model 切模型 · /effort 切档位（只改这个会话）\n/usage 看剩余额度\n/close 关闭并归档可恢复的对话' % SCREEN_LINES)
MENU_KEYS = [['1', '2', '3', '4', '5'], ['Up', 'Down', 'Space', 'Enter', 'Escape']]
KEY_LABELS = {'Up': '↑', 'Down': '↓', 'Space': '空格', 'Enter': '回车', 'Escape': 'Esc'}

HOME = Path.home()
# Files an agent may not send to Telegram, even when asked to: this is a guard against mistakes, not a sandbox
# (the agents run with full permissions).
BLOCKED_DIRS = [HOME / '.ssh', HOME / '.gnupg', HOME / 'Library/Keychains', HOME / '.aws', HOME / '.config/op',
                HOME / '.config/gh', HOME / '.docker', HOME / '.kube', HOME / '.password-store']
BLOCKED_FILES = [HOME / '.netrc', HOME / '.npmrc', HOME / '.pypirc', HOME / '.git-credentials',
                 HOME / '.pi/agent/auth.json', HOME / '.pi/agent/mcp.json',
                 HOME / '.codex/auth.json', HOME / '.claude/.credentials.json', HOME / '.claude.json']
BLOCKED_NAME = re.compile(r'(^\.env(\..+)?$|credential|secret|passw(or)?d|\.pem$|\.key$|\.p12$|\.pfx$|\.keystore$|'
                          r'\.jks$|\.kdbx$|keychain|^id_(rsa|dsa|ecdsa|ed25519)|token.*\.(json|txt|env)$|^token$)', re.I)
ENV_TEMPLATE = re.compile(r'^\.env\.(example|sample|template)$', re.I)


def load_token(service=KEYCHAIN_SERVICE):
    """The bot token from the login keychain, or None when it is not there or not shaped like one."""
    try:
        result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', service,
                                 '-a', KEYCHAIN_ACCOUNT, '-w'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    token = result.stdout.strip()
    return token if result.returncode == 0 and TOKEN_SHAPE.fullmatch(token) else None


def blocked_path(path, *, private_project=False):
    """Why the file must not go to Telegram, or ''. Checks the path as written and as resolved."""
    for candidate in {Path(os.path.abspath(path)), Path(os.path.realpath(path))}:
        name = candidate.name
        if BLOCKED_NAME.search(name) and not ENV_TEMPLATE.fullmatch(name):
            return '文件名像密钥或凭据'
        for folder in BLOCKED_DIRS + [HOME / '.agent-chat']:
            if candidate == folder or folder in candidate.parents:
                return '在不外发的目录里'
        if HOME / '.agentsbot' in candidate.parents:
            parts = candidate.relative_to(HOME / '.agentsbot').parts
            if (not private_project or len(parts) < 4 or parts[0] != 'dialogs'
                    or not re.fullmatch('[0-9a-f]{24}', parts[1]) or parts[2] != 'project'):
                return '私人助手数据不可外发'
        if candidate in BLOCKED_FILES:
            return '是凭据文件'
        openclaw = HOME / '.openclaw'
        if openclaw in candidate.parents and not any(part.startswith('workspace') for part in candidate.relative_to(openclaw).parts[:1]):
            return '是 OpenClaw 的配置或凭据'
    return ''


def agy_file(project, path, *, native_pi=False):
    """Pin an artifact for confirmation. Native Pi can also work outside its initial directory."""
    candidate = Path(path)
    inside = bool(project and candidate.is_relative_to(project))
    if not candidate.is_absolute() or not inside and not native_pi:
        raise ValueError('只可确认回传项目内的非敏感文件')
    if inside and any(p.startswith('.') for p in candidate.relative_to(project).parts):
        raise ValueError('不能回传隐藏文件')
    reason = blocked_path(path, private_project=inside)
    if reason:
        raise ValueError(reason)
    try:
        if candidate.resolve(strict=True) != candidate:
            raise ValueError('不能发送链接')
        st = candidate.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
            raise ValueError('不是本人拥有的独立普通文件')
        if not 0 < st.st_size <= SEND_FILE_LIMIT:
            raise ValueError('文件为空或超过 50 MB')
        return st
    except (OSError, RuntimeError):
        raise ValueError('找不到或打不开') from None


def unchanged(a, b):
    return os.path.samestat(a, b) and (a.st_size, a.st_ctime_ns) == (b.st_size, b.st_ctime_ns)


def read_outgoing(path, *, expected=None):
    """The bytes of a file an agent asked to send: a non-empty regular file within the size limit."""
    if not os.path.isabs(path):
        raise ValueError('要写绝对路径')
    reason = blocked_path(path, private_project=expected is not None)
    if reason:
        raise ValueError(reason)
    try:
        fd = os.open(os.path.realpath(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ValueError('找不到或打不开') from None
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('不是普通文件')
        if not info.st_size:
            raise ValueError('是空文件')
        if info.st_size > SEND_FILE_LIMIT:
            raise ValueError('超过 50 MB')
        if expected and not unchanged(expected, info):
            raise ValueError('文件已变化，请重新确认')
        data = file.read(SEND_FILE_LIMIT + 1)
        if expected and (len(data) != expected.st_size or not unchanged(expected, os.fstat(file.fileno()))):
            raise ValueError('读取时文件已变化')
        return data


class Bridge:
    def __init__(self, host, client, user_id, *, home=None, clock=time.time, private=False, expected_id=None):
        self.private, self.expected_id = private, expected_id
        self.verified = threading.Event()
        self.ready = threading.Event()
        self.restarts = None
        self.last_input = {}
        self.host, self.client, self.user = ScopedHost(host, private), client, int(user_id)
        self.home = home or Path.home()
        self.clock = clock
        self.lock = threading.RLock()
        self.state = self.host.load(STATE, {})
        self.state.setdefault('offset', 0)
        self.state.setdefault('topics', {})
        for topic in self.state['topics'].values():
            topic.setdefault('rev', secrets.token_hex(12))
            topic.setdefault('phase', 'closed' if topic.get('closed') else 'active')
        self.missing = set()
        self.recovery = Recovery(self)
        self.conversations = Conversations(self)
        # message_id -> {'message', 'sending'}: chat messages fetched (the offset is already past them) and not yet
        # handled. A restart mid-transcription lost a voice note without a trace (2026-12-06); start() resumes them.
        self.state.setdefault('inflight', {})
        self.live = {}           # topic -> runtime only: progress and menu messages
        self.queues = {}
        self.username = None
        self.buttons = {}        # callback id -> (created, payload)
        self.held = {}           # unbound topic -> messages waiting for the agent choice
        self.creating = set()    # sessions /new has made and not bound yet
        self.creating_titles = set()  # reserve a private number until bind() or creation failure
        self.private_starts = 0
        self.trust_waits = set()
        self.adopt_retry = {}    # (name, created) -> when to try making its topic again
        self.status = {'enabled': True, 'failures': 0}
        self.ignored = 0
        self.stopped = threading.Event()
        if self.private:
            self.history = History(private_actions.brain(self.home))
            self.history_cards = {}

    # ---- state ------------------------------------------------------------------------------------

    def persist(self):
        with self.lock:
            if not self.stopped.is_set():  # a stopped bridge's leftover threads must not overwrite anything
                self.host.save(STATE, self.state)

    def topic(self, thread):
        return self.state['topics'].get(str(thread))

    def has_pending(self, thread):
        return any(thread_of(entry['message'])==thread for entry in self.state['inflight'].values())

    def change(self, bound, **fields):
        """Serialise lifecycle commits with the offset/inflight journal. Never act on a failed commit."""
        with self.lock:
            if self.stopped.is_set() or self.thread_for(bound) is None:
                raise Refused('会话已经变化，请刷新。')
            before = bound.copy()
            bound.update(fields)
            # Carry only not-yet-sent messages through the same conversation's reconnect.
            # Fresh starts, agent switches, closes and unrelated revisions never inherit input.
            moved = []
            if (((before['phase'],bound['phase']) in (('active','offline'),('offline','restoring'),('restoring','active'))
                    or before['phase']=='active' and bound['phase']=='restoring' and bound.get('upgrading'))
                    and not (bound.get('fresh') or before['phase']=='restoring' and before.get('fresh'))):
                for entry in self.state['inflight'].values():
                    m = entry['message']
                    if (not entry.get('sending') and not m.get('_replayed') and m.get('_binding') == before['rev']
                            and self.topic(thread_of(m)) is bound):
                        m['_binding'] = bound['rev']
                        moved.append(m)
            try:
                self.persist()
            except OSError as exc:
                for m in moved:
                    m['_binding'] = before['rev']
                bound.clear()
                bound.update(before)
                print('telegram: state write failed error=%s' % type(exc).__name__, flush=True)
                raise Refused('会话状态未能保存，操作已停止，请检查磁盘。') from None

    @staticmethod
    def matches(bound, session):
        return (session and session['name'] == bound['session'] and session['created'] == bound['created']
                and (not bound.get('pane') or bound['pane'] == session['pane'])
                and (not bound.get('run') or bound['run'] == session['run']))

    def archives(self):
        return self.conversations.cards()

    def web_topic(self, session):
        with self.lock:
            return next((t for t in self.state['topics'].values()
                         if not t.get('closed') and self.matches(t, session)), None)

    def web_binding(self, session):
        return (self.web_topic(session) or {}).get('rev')

    def close_web(self, session, revision):
        """Caller owns the same session lock as /close."""
        with self.lock:
            if revision != self.web_binding(session):
                raise Refused('绑定已经变化，请重新确认关闭。')
            thread = next((int(k) for k, t in self.state['topics'].items() if t['rev'] == revision), None)
        if thread is None:
            self.conversations.close_unbound(session)
        else:
            self.close_bound(thread, self.topic(thread), revision)

    def close_bound(self, thread, bound, revision, message_id=None):
        session = self.current(bound)
        # A first answer or model switch can land between watcher polls.
        seen = self.observe(bound)
        if seen and 'raw' in seen:
            self.recovery.track(bound, seen, revision)
        with self.lock:
            if bound['phase'] != 'active' or bound['rev'] != revision:
                raise Refused('会话已经变化，请重新确认关闭。')
            self.change(bound, phase='closing', rev=secrets.token_hex(12), forget=False)
        try:
            self.host.close_session(session['name'])
        except (OSError, RuntimeError, subprocess.SubprocessError):
            # Reconcile a failed or uncertain kill from fresh tmux evidence, never repeat it.
            self.finish_close(thread, bound)
            raise Refused('未确认关闭结果，请刷新查看。') from None
        self.finish_close(thread, bound, message_id, killed=True)

    def finish_close(self, thread, bound, message_id=None, killed=False):
        if not killed and not bound.get('forget'):
            rows = self.host.list_sessions(bound['session'])
            if any(self.matches(bound, s) for s in rows):
                self.change(bound, phase='active')
                return
        if self.end(thread, '已关闭', announce=False) and not self.drop_topic(thread):
            if message_id:
                self.edit(message_id, '已关闭会话；话题没删掉，可以手动删。')
            self.rename_topic(thread, '✖ ' + bound['title'])

    def disconnected(self, thread, bound):
        with self.lock:
            if bound['phase'] != 'active' or self.topic(thread) is not bound:
                return
            if bound['rev'] not in self.missing:
                self.missing.add(bound['rev'])
                return
            self.missing.discard(bound['rev'])
            anchor = bound.get('anchor') or {}
            interrupted = anchor.get('turn') if anchor.get('state') in ('open', 'error') else None
            self.change(bound, phase='offline', rev=secrets.token_hex(12), disconnected_at=self.now_ms(),
                        interrupted=interrupted)
            live = self.live.pop(str(thread), {})
        for key in ('progress', 'menu'):
            if live.get(key):
                self.delete(live[key])
        if bound.get('progress'):
            self.forget_progress(bound)
        print('telegram: disconnected=1 agent=%s' % bound['agent'], flush=True)
        self.recovery.show(thread, bound)

    def mark(self, **fields):
        with self.lock:
            self.status.update(fields)
            if not self.stopped.is_set():
                self.host.save(STATUS, self.status)

    def failed(self, error):
        self.mark(failures=self.status.get('failures', 0) + 1, last_error=error.summary(), failed_at=self.now_ms())

    def now_ms(self):
        return int(self.clock() * 1000)

    # ---- Telegram calls -----------------------------------------------------------------------------

    def call(self, method, params=None, **kwargs):
        """A send-lane call, once more after a flood wait or a dropped connection."""
        for attempt in (1, 2):
            try:
                result = self.client.call(method, params, **kwargs)
                if self.status.get('failures') or self.now_ms() - self.status.get('send_ok_at', 0) > 60000:
                    self.mark(send_ok_at=self.now_ms(), failures=0)
                return result
            except telegram_api.TelegramError as exc:
                if attempt == 1 and (exc.retry_after or exc.kind == 'network' and method != 'createForumTopic'):
                    time.sleep(min(exc.retry_after or 2, 30))
                    continue
                self.failed(exc)
                print('telegram: %s failed' % exc.summary(), flush=True)
                raise

    def say(self, thread, text, *, buttons=None, reply_to=None, plain=None):
        """Send HTML to the main chat (thread None) or a topic; returns the message id."""
        params = {'chat_id': self.user, 'text': text, 'parse_mode': 'HTML', 'message_thread_id': thread,
                  'link_preview_options': {'is_disabled': True}}
        if buttons:
            params['reply_markup'] = {'inline_keyboard': buttons}
        if reply_to:
            params['reply_parameters'] = {'message_id': reply_to, 'allow_sending_without_reply': True}
        try:
            return self.call('sendMessage', params)['message_id']
        except telegram_api.TelegramError as exc:
            if exc.kind == 'api' and 'parse' in exc.description.lower() and plain is not None:
                params.pop('parse_mode')
                params['text'] = plain
                return self.call('sendMessage', params)['message_id']
            if exc.kind == 'api' and 'thread not found' in exc.description.lower() and thread:
                self.end(thread, None)  # the user deleted the topic: never fall back to the main chat
            raise

    def edit(self, message_id, text, buttons=None):
        params = {'chat_id': self.user, 'message_id': message_id, 'text': text, 'parse_mode': 'HTML',
                  'link_preview_options': {'is_disabled': True}, 'reply_markup': {'inline_keyboard': buttons or []}}
        try:
            self.call('editMessageText', params)
        except telegram_api.TelegramError as exc:
            if 'not modified' not in exc.description:
                raise

    def delete(self, message_id):
        try:
            self.call('deleteMessage', {'chat_id': self.user, 'message_id': message_id})
        except telegram_api.TelegramError:
            pass  # already gone, or too old to delete: it stays, which is harmless

    def button(self, label, **payload):
        now = self.clock()
        with self.lock:
            for key in [k for k, (made, _) in self.buttons.items() if now - made > BUTTON_SECONDS]:
                del self.buttons[key]
            if payload.get('session') and payload['kind'] != 'bind':
                owner = next((t for t in self.state['topics'].values() if not t.get('closed')
                              and t['session'] == payload['session'] and t['phase'] == 'active'), None)
                if owner:
                    payload.setdefault('rev', owner['rev'])
            key = secrets.token_hex(6)
            self.buttons[key] = (now, payload)
        return {'text': label, 'callback_data': key}

    def notice(self, thread, text, reply_to=None):
        """Plain text; one longer than a message (a long voice transcript) goes out in several."""
        first = None
        for markup, _ in telegram_format.split_long([(telegram_format.escape(text), text)]):
            try:
                sent = self.say(thread, markup, reply_to=reply_to)
            except telegram_api.TelegramError:
                break
            first = first or sent
        return first

    # ---- receiving ----------------------------------------------------------------------------------

    def start(self):
        me = None
        delay = 2
        while not self.stopped.is_set():
            try:
                me = self.client.call('getMe', lane='poll')
                break
            except telegram_api.TelegramError as exc:
                self.failed(exc)
                if exc.kind == 'api' and exc.status in (401, 404):
                    print('telegram: the bot token was refused; Telegram stays off', flush=True)
                    self.mark(enabled=False)
                    return
                print('telegram: %s, retrying' % exc.summary(), flush=True)
                self.stopped.wait(delay)
                delay = min(delay * 2, 60)
        if me is None:
            return
        identity = [int(me['id']), self.user]
        if ((self.expected_id is not None and identity[0] != self.expected_id)
                or self.private and not me.get('has_topics_enabled')
                or self.state.get('owner', identity) != identity
                or any(bool(t.get('private')) != self.private for t in self.state['topics'].values())):
            self.mark(enabled=False, reason='机器人、用户或话题配置不匹配，未重放旧状态')
            return
        self.state['owner'] = identity
        self.conversations.load_legacy()
        self.persist()
        self.verified.set()
        self.username = me.get('username')
        # A message ID only identifies the original bot's private chat. Never replay it against a new one.
        self.screen_expiry = self.state.setdefault('screen_expiry', {}).setdefault(f"{me['id']}:{self.user}", {})
        for mid, due in list(self.screen_expiry.items()):
            self.schedule_screen_delete(int(mid), due)
        print('telegram: ready as @%s, private-chat topics %s' % (
            me.get('username', '?'), 'on' if me.get('has_topics_enabled') else 'OFF (turn on Threaded Mode in @BotFather)'), flush=True)
        self.clear_stale_progress()
        for key, bound in list(self.state['topics'].items()):
            if bound['phase'] == 'closing':
                try:
                    self.finish_close(int(key), bound)
                except (RuntimeError, subprocess.SubprocessError, telegram_api.TelegramError, Refused) as exc:
                    print('telegram: close verification error=%s' % type(exc).__name__, flush=True)
            elif bound['phase'] == 'restoring':
                try:
                    self.recovery.restore(bound, restart=True)
                except Refused as exc:
                    self.notice(int(key), str(exc))
        self.resume_inflight()
        self.ready.set()
        if self.restarts:
            self.restarts.resume()
        try:
            commands = [{'command': c, 'description': d} for c, d in (
                ('new', '新建 Agent 会话'), ('sessions', '我的对话：进入、恢复、重开归档'),
                ('restart', '工作和助手全部话题空闲后原地升级'),
                ('commands', '本会话支持的原生命令'), ('cancel', '打断（Esc）'),
                ('clear', '开新对话'), ('screen', '看终端最后几行（1 分钟后自动删除）'), ('model', '切模型'), ('effort', '切档位'), ('usage', '看剩余额度与恢复时间'),
                ('account', '一键切换或管理双账号（Codex / Pi）'),
                ('login', '登录 Google（Antigravity 话题）'), ('close', '关闭并归档可恢复的对话'), ('help', '用法'))]
            if self.private:
                commands = [c for c in commands if c['command'] != 'login']
                commands[0]['description'] = '新建私人助手对话'
                commands.extend([{'command': 'tasks','description':'本话题后台任务、模型与待审建议'},
                                 {'command': 'history', 'description': '按原话、日期或意思查私人历史'},
                                 {'command': 'search', 'description': '联合查记忆、历史和经验库'},
                                 {'command': 'kb', 'description': '只查经验库资料'},
                                 {'command': 'skills', 'description': '私人技能与公共库、发现经验、验证与回退'},
                                 {'command': 'agent', 'description': '当前助手和可用能力'},
                                 {'command': 'memory', 'description': '查看、审核和撤销私人记忆'},
                                 {'command': 'review', 'description': '预览复盘范围及自动设置'}])
            if self.client.call('setMyCommands', {'commands': commands, 'scope': {'type': 'all_private_chats'}}):
                print('telegram: menu=1 restart=1 private=%d' % self.private, flush=True)
        except telegram_api.TelegramError as exc:
            print('telegram: %s (command menu not set)' % exc.summary(), flush=True)
        threading.Thread(target=self.watch, daemon=True, name='telegram-watch').start()
        threading.Thread(target=quota_resume.serve,args=(self,),daemon=True,name='quota-timer').start()
        if self.private:
            if self.history.memory.index.exists():
                try:
                    skills = Skills(self.history.memory)
                    skills.initialize()
                    originals = skills.sources()
                    print('AgentsBot skills: ready=1 active=%d originals=%d unreadable=%d' %
                          (len(skills.catalog()),sum('path' in r for r in originals),
                           sum('path' not in r for r in originals)), flush=True)
                except SKILL_ERRORS as exc:
                    print('AgentsBot skills: error='+type(exc).__name__,flush=True)
                threading.Thread(target=private_controls.serve,args=(self,),daemon=True,name='assistant-jobs').start()
                threading.Thread(target=private_recall.serve, args=(self,),
                                 daemon=True, name='assistant-index').start()
            threading.Thread(target=self.monitor_brain, daemon=True, name='assistant-health').start()
            threading.Thread(target=self.auto_review, daemon=True, name='assistant-review').start()
        self.poll()

    def monitor_brain(self):
        while not self.stopped.wait(30):
            try:
                private_health.inspect(self)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self.mark(alert_error=type(exc).__name__)
                print('AgentsBot: alert queue error=%s' % type(exc).__name__, flush=True)

    def auto_review(self):
        """No assistant message or tool call can enable this scheduler."""
        memory = private_actions.brain(self.home)
        while not self.stopped.wait(10):
            try:
                private_inbox.tick(self)
                with memory.locked() as db:
                    dialog = db['automatic']
                if not dialog:
                    continue
                with self.lock:
                    matches = [(int(k), b) for k, b in self.state['topics'].items()
                               if b.get('phase') == 'active' and (b.get('anchor') or {}).get('dialog') == dialog]
                if len(matches) != 1:
                    continue
                thread, bound = matches[0]
                result = private_review.review(memory, dialog, 'scheduled')
                if result and result.startswith('已复盘'):
                    self.notice(thread, result + ' 发送 /memory 审核。')
            except (OSError, ValueError, KeyError, telegram_api.TelegramError) as exc:
                print('AgentsBot review: error=%s' % type(exc).__name__, flush=True)

    def poll(self):
        delay = 2
        while not self.stopped.is_set():
            try:
                updates = self.client.call('getUpdates', {'offset': self.state['offset'], 'timeout': POLL_SECONDS,
                                                          'allowed_updates': ['message', 'callback_query']},
                                           lane='poll', timeout=POLL_SECONDS + 15)
            except telegram_api.TelegramError as exc:
                self.failed(exc)
                print('telegram: %s, retrying in %ds' % (exc.summary(), exc.retry_after or delay), flush=True)
                self.stopped.wait(exc.retry_after or (30 if exc.status == 409 else delay))
                delay = min(delay * 2, 60)
                continue
            delay = 2
            if self.status.get('failures') or self.now_ms() - self.status.get('poll_ok_at', 0) > 60000:
                self.mark(poll_ok_at=self.now_ms(), failures=0)
            for update in updates or ():
                with self.lock:
                    # Saved before the update is handled, so Telegram will not send it again: a chat message is
                    # kept in 'inflight' until handled instead (resume_inflight), and nothing is typed twice.
                    self.state['offset'] = max(self.state['offset'], update['update_id'] + 1)
                self.dispatch(update)

    def allowed(self, sender, chat):
        ok = (sender or {}).get('id') == self.user and (chat or {}).get('id') == self.user and chat.get('type') == 'private'
        if not ok and (chat or {}).get('id') != self.user:  # the bot's own notices in our chat (a topic it made) are no outsiders
            self.ignored += 1
            if self.ignored in (1, 10, 100):
                print('telegram: ignored %d update(s) from outside the allowed private chat' % self.ignored, flush=True)
        return ok

    def dispatch(self, update):
        message = update.get('message')
        callback = update.get('callback_query')
        if message:
            if not self.allowed(message.get('from'), message.get('chat')):
                return self.persist()
            if any(key.startswith('forum_topic_') or key.startswith('general_forum_topic_') for key in message):
                return self.persist()  # topic created/edited/closed notices
            addressed = re.match(r'^/[A-Za-z0-9_]+@(\w+)', message.get('text') or '')
            if addressed and addressed[1].lower() != (self.username or '').lower():
                return self.persist()
            if self.private and command_of(message)[0] == 'new' and self.trust_waits:
                # A second /new in this queue would otherwise launch after the first prompt resolved.
                self.persist()
                return self.notice(thread_of(message), '私人 Pi 正在等待项目确认，请先处理主聊天里的提示。')
            bound = self.topic(thread_of(message))
            if self.private or not bound or bound['agent'] == 'agy':
                # Even held messages (before the agent is chosen) enter the restart journal.
                if agy_login.looks_like_code(json.dumps(message, ensure_ascii=False).replace('\\n', ' ')):
                    self.persist()
                    return self.notice(thread_of(message), agy_login.PRIVATE)
                if (message.get('text') or '').strip() == 'agy login':
                    message = {**message, 'text': '/login'}
            with self.lock:
                if bound:
                    message['_binding'] = bound['rev']
                if batchable(message):
                    self.state['inflight'][str(message['message_id'])] = {'message': message}
                self.persist()
            self.enqueue(thread_of(message), ('message', message))
        elif callback:
            self.persist()
            source = callback.get('message') or {}
            if not self.allowed(callback.get('from'), source.get('chat')):
                return
            self.enqueue(thread_of(source), ('callback', callback))
        else:
            self.persist()

    def resume_inflight(self):
        """Chat messages a restart caught between fetching and handling. Not yet on their way to the agent: handled
        again now. Already being typed in: maybe sent, so the user is asked to look instead of it going in twice."""
        with self.lock:
            left = sorted(self.state['inflight'].values(), key=lambda entry: entry['message']['message_id'])
        for entry in left:
            message = entry['message']
            if entry.get('sending'):
                self.handled([message])
                self.notice(thread_of(message), 'Agent Chat 重启时这条正在发给 Agent，可能没发出去：看一眼会话，没收到就重发。',
                            reply_to=message['message_id'])
            elif not message.get('_binding') or (self.topic(thread_of(message)) or {}).get('rev') != message['_binding']:
                self.handled([message])
                self.notice(thread_of(message), '消息目标已变化，没发给 Agent，请核对后重发。')
            else:
                message['_replayed'] = True
                self.enqueue(thread_of(message), ('message', message))

    def handled(self, messages):
        with self.lock:
            for message in messages:
                self.state['inflight'].pop(str(message['message_id']), None)
        self.persist()

    def sending(self, messages):
        with self.lock:
            for message in messages:
                entry = self.state['inflight'].get(str(message['message_id']))
                if entry:
                    entry['sending'] = True
        self.persist()

    def enqueue(self, thread, item):
        with self.lock:
            box = self.queues.get(thread)
            if box is None:
                box = self.queues[thread] = queue.Queue()
                threading.Thread(target=self.work, args=(thread, box), daemon=True, name='telegram-%s' % thread).start()
        box.put(item)

    def work(self, thread, box):
        pending = None
        while True:
            item = pending or box.get()
            pending = None
            try:
                if item[0] == 'message' and batchable(item[1]):
                    batch = [item[1]]
                    deadline = time.monotonic() + BATCH_LIMIT
                    while len(batch) < BATCH_ITEMS:
                        wait = min(BATCH_QUIET, deadline - time.monotonic())
                        if wait <= 0:
                            break
                        try:
                            following = box.get(timeout=wait)
                        except queue.Empty:
                            break
                        if following[0] == 'message' and batchable(following[1]):
                            batch.append(following[1])
                        else:
                            pending = following
                            break
                    try:
                        if pending and pending[0] == 'message' and command_of(pending[1])[0] == 'cancel':
                            self.notice(thread, '还没发出的 %d 条消息已丢弃。' % len(batch))
                        else:
                            self.handle_batch(thread, batch)
                    finally:
                        self.handled(batch)
                elif item[0] == 'message':
                    self.handle_command(thread, item[1])
                else:
                    self.handle_callback(thread, item[1])
            except telegram_api.TelegramError:
                pass  # already counted and logged by call()
            except Refused as exc:
                self.notice(thread, str(exc))
            except RuntimeError as exc:  # the host's CLI helpers raise these with a message meant for users
                self.notice(thread, '没成功：%s' % str(exc)[:300])
            except Exception as exc:  # a bug must not stop this topic's queue
                print('telegram: %s at %s while handling a %s' % (type(exc).__name__, where(exc), item[0]), flush=True)
                self.notice(thread, '出错了（%s），这一条没有处理。' % type(exc).__name__)

    # ---- commands -----------------------------------------------------------------------------------

    def handle_command(self, thread, message):
        name, args = command_of(message)
        bound = self.topic(thread) if thread else None
        live = bool(bound) and not bound.get('closed')
        if name == 'restart':
            if not native_commands.direct(message,name,self.username):
                raise Refused('请本人直接发送 /restart，不要引用、转发或带参数。')
            if not self.restarts:
                raise Refused('话题管理还没就绪，请稍后再试。')
            return self.restarts.request(self,thread)
        if name == 'account':
            if not native_commands.direct(message,name,self.username,arguments=True):
                raise Refused('请本人直接发送 /account 或 /account a|b。')
            return self.show_account(thread, bound if live else None, args)
        if message.get('_binding') and (not bound or message['_binding'] != bound['rev']):
            return self.notice(thread, '会话已经变化，请重新发命令。')
        # A topic without a live session is used for the session /new or /sessions picks; from a topic that
        # has one, the pick gets a new topic.
        free = None if live else thread
        if self.private:
            if name=='tasks':
                if not live or not native_commands.direct(message,name,self.username):
                    raise Refused('请在私人话题直接发 /tasks。')
                dialog = (self.current(bound) if bound['phase']=='active' else bound.get('anchor') or {}).get('dialog')
                try:
                    return private_controls.menu(self,thread,dialog)
                except private_actions.Conflict as exc:
                    raise Refused(str(exc)) from None
            if name=='skills':
                if not native_commands.direct(message,name,self.username,arguments=True):
                    raise Refused('请本人直接发 /skills 或 /skills 主题。')
                return skill_card.Card(self,thread,bound).render(dict(action='find',query=args) if args else {})
            if name in ('history','search','kb'):
                if not args or not native_commands.direct(message, name, self.username, arguments=True):
                    raise Refused(f'请直接发 /{name} 关键词，不要引用或转发。')
                dialog = ((bound or {}).get('anchor') or {}).get('dialog')
                if bound and bound.get('phase') == 'active':
                    dialog = self.current(bound).get('dialog')
                try:
                    corpus = {'history':'history','search':'all','kb':'knowledge'}[name]
                    card = history_card.Card(self, thread, bound, args, dialog, corpus)
                except private_actions.Conflict as exc:
                    raise Refused(str(exc)) from None
                return card.render()
            if name in ('memory', 'review'):
                if not native_commands.direct(message, name, self.username):
                    raise Refused('请本人直接发送 /memory 或 /review，不要引用、转发或带参数。')
                if thread is None:
                    return private_inbox.telegram(self, None, None, dict(menu=name))
                return private_actions.telegram(self, thread, bound, dict(menu=name, source=thread, rev=message.get('_binding')))
            if name in ('start', 'help', 'agent'):
                if bound and bound['phase'] == 'active' and not self.current(bound).get('native_pi'):
                    return self.notice(thread, '这个话题仍在旧版沙箱。用 /new 开原生 Pi 对话；要保留上下文，'
                                       '在原终端退出 Pi 后回到这里直接发消息即可。')
                return self.notice(thread, 'AgentsBot · 原生 Pi。可读写本机文件、联网、运行命令，使用本机 Skill 和 MCP。'
                                   '/search 关键词 联合检索；/kb 关键词 查经验库；/history [日期] 关键词 查历史；/skills 私人技能与公共库；/memory 审核，/review 复盘，/tasks 后台与模型。\n'
                                   '/new 用最小空号（助手1号、助手2号…），待恢复话题保留编号；也可 /new 标题；/sessions [名称] 找回已关闭对话；断开后直接发消息自动接回；/close 关闭并归档；/restart 工作和助手全部运行话题空闲后原地升级；/model 切模型，/effort 切档位，/usage 看额度。')
            if name == 'new':
                if not native_commands.direct({**message, 'text': '/new'}, 'new', self.username):
                    return self.notice(thread, '请本人直接发 /new。')
                return self.new_session('pi', args, free, None)
            if name == 'login':
                return self.notice(thread, '请在工作 Bot 使用这个命令。')
        if name in ('start', 'help') or (thread is None and not name):
            return self.say(thread, HELP_TOPIC if live else HELP_MAIN)
        if name == 'new':
            if getattr(self.host, 'AGY_WORK', False) and args.startswith('agy '):
                return self.offer_projects(thread, free, '', args[4:].strip())
            return self.offer_agents(thread, args, into=free)
        if name == 'sessions':
            return self.conversations.show(thread, free, args)
        if live and bound['phase'] != 'active':
            if name=='usage' and bound.get('quota'):
                if self.private and bound['quota'].get('target'):
                    return self.recovery.show(thread,bound,force=True)
                return self.notice(thread,bound['quota']['note'])
            if name == 'close' and bound['phase']=='offline':
                return self.recovery.callback(thread, dict(topic=thread,rev=bound['rev'],action='forget'))
            return self.notice(thread, '当前会话未连接，直接发消息自动接回，或发 /sessions 查看。')
        if name == 'usage':
            return self.show_usage(thread, bound if live else None)
        if name == 'login':
            if args:
                return self.notice(thread, agy_login.PRIVATE)
            if not live or bound['agent'] != 'agy':
                return self.notice(thread, '请先用 /new 选择 Antigravity，再到它的话题里发 /login。')
            session = self.current(bound)
            if agy_login.signed_in(self.host.AGENTS['agy']['command'], Path.home()):
                if session.get('agy_native'):
                    result = self.host.ask_agy(session, 'logged_in')
                    if result.get('error'):
                        raise Refused(result['error'])
                return self.notice(thread, 'Antigravity 已登录，可以直接聊天或用 /usage 查看额度。')
            base = agy_web_url(self.host.PORT)
            if not base:
                return self.notice(thread, '未找到本机的 HTTPS 入口。请在 Agent Chat 网页打开这个会话，点「登录」。')
            url = base + '#agy-login=' + quote(session['name'], safe='') + ':' + str(session['created'])
            return self.say(thread, '在手机浏览器打开 Agent Chat，按提示登录 Google。授权码只填在登录窗口，不要发给机器人。',
                            buttons=[[{'text': '登录 Antigravity', 'url': url}]])
        if thread is None:
            return self.notice(None, '这里可以用 /new、/sessions、/restart、/help；跟 Agent 说话请到它的话题里。')
        if not live:
            return self.notice(thread, self.ended_text(bound))
        if name in ('commands', 'session', 'compact', 'context'):
            if not native_commands.direct(message, name, self.username):
                return self.notice(thread, '请本人直接发送小写命令，不要带参数、引用或转发。')
            available = native_commands.COMMANDS.get(bound['agent'], ())
            if name == 'commands':
                labels = {'session': '查看统计', 'compact': '压缩上下文（需确认）'}
                return self.notice(thread, '\n'.join('/' + k + ' ' + labels[k] for k in available)
                                   or '当前 Agent 暂无可用原生命令。')
            return self.native(thread, bound, name, message['_binding'])
        if name == 'screen':
            return self.show_screen(thread, bound)
        if name == 'cancel':
            if bound['agent'] == 'agy':
                def cancel(session):
                    result = self.host.ask_agy(session, 'cancel')
                    if result.get('error'):
                        raise Refused(result['error'])
                self.act(thread, bound, cancel)
                return self.notice(thread, '已请求取消当前轮。')
            self.act(thread, bound, lambda session: self.host.send_keys(session['name'], 'Escape', pause=0), intent='cancel')
            return self.notice(thread, '已按 Esc。')
        if name == 'clear':
            agent = bound['agent']
            self.act(thread, bound, lambda session: self.host.slash(
                session['name'], self.host.AGENTS[agent]['new'], agent=agent,
                before_enter=lambda: self.recovery.before_input(bound, 'new')))
            return self.notice(thread, '已开新对话。')
        if name in ('model', 'effort'):
            return self.offer_options(thread, bound, name)
        if name == 'close':
            note = ('关闭后可从 /sessions 找回原对话。' if bound.get('anchor') and not bound.get('unverified')
                    else '尚未核实可恢复的历史，关闭后可能无法找回。')
            return self.say(thread, '确认关闭？Agent 会退出，Telegram 话题会删除。'+note,
                            buttons=[[self.button('确认关闭', kind='close', topic=thread, session=bound['session']),
                                      self.button('算了', kind='dismiss')]])
        return self.notice(thread, '没有这个命令。/commands 看本会话的原生命令，/help 看平台用法。')

    def native(self, thread, bound, command, revision, confirmation=None):
        with self.session_lock(bound['session']):
            if revision != bound['rev']:
                raise Refused('原会话已变化，请重新发命令。')
            result = native_commands.execute(self.host, self.current(bound), command, confirmation)
        if result.get('confirm'):
            return self.say(thread, result['notice'], buttons=[[
                self.button('确认压缩', kind='compact', rev=revision, token=result['confirm']),
                self.button('算了', kind='dismiss')]])
        return self.notice(thread, result['notice'])

    def offer_agents(self, thread, nickname='', *, into=None):
        """Asks in `thread`; the new session goes into topic `into`, or a new topic when that is None."""
        buttons = [self.button(info['label'], kind='new', agent=agent, nickname=nickname, topic=into)
                   for agent, info in self.host.AGENTS.items()]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if into is None:
            text = '选一个 Agent：' if thread is None else '选一个 Agent，会新建一个话题：'
        else:
            text = '这个话题还没有会话。选一个 Agent' + ('，刚才的消息会在建好后发过去' if into in self.held else '') + '：'
        return self.say(thread, text, buttons=rows)

    def offer_projects(self, thread, into, nickname, path=None):
        try:
            projects = [str(self.host.agy_native.project(path))] if path else self.host.agy_projects()
        except ValueError as exc:
            raise Refused(str(exc)) from None
        rows, lines = [], []
        for number, p in enumerate(projects, 1):
            try:
                info = Path(p).stat()
            except OSError:
                continue
            lines.append(f'{number}. <code>{telegram_format.escape(p)}</code>')
            rows.append([self.button(f'{number}. 在此开发 · ' + p[-40:], kind='agy-project', topic=into,
                                     source=thread, nickname=nickname, project=p, directory=info)])
        title = '确认用 AGY 开发这个项目：' if path else '选择 AGY 项目（可读写文件、运行测试）：'
        return self.say(thread, '\n'.join([title, *lines,
            '其他目录：<code>/new agy ~/项目路径</code>。首次信任需在原终端确认。']), buttons=rows or None)

    def show_screen(self, thread, bound):
        session = self.current(bound)
        text = self.host.clean(self.host.screen(session['name']))
        if session.get('agy_native'):
            self.host.update_agy_turn(session)
            text = self.host.agy_display(session, text)
        tail = '\n'.join(text.split('\n')[-SCREEN_LINES:]) or '（屏幕是空的）'
        markup, _ = telegram_format.code_blocks(tail.split('\n'), '')[-1]
        mid = self.say(thread, markup)
        due = self.clock() + SCREEN_SECONDS
        with self.lock:
            self.screen_expiry[str(mid)] = due
            self.schedule_screen_delete(mid, due)
            self.persist()
        return mid

    def schedule_screen_delete(self, mid, due):
        # Independent of the topic and its progress message: each screen gets its own full minute.
        threading.Thread(target=self.expire_screen, args=(mid, due), daemon=True, name='telegram-screen').start()

    def expire_screen(self, mid, due):
        delay = max(0, due - self.clock())
        while not self.stopped.wait(delay):
            try:
                self.client.call('deleteMessage', {'chat_id': self.user, 'message_id': mid}, lane='screen')
                print('telegram: screen_deleted=1', flush=True)
            except telegram_api.TelegramError as exc:
                if 'message to delete not found' not in exc.description.lower():
                    print('telegram: screen_deleted=0 status=%s' % (exc.status or exc.kind), flush=True)
                    transient = exc.kind == 'network' or exc.status == 429 or (exc.status or 0) >= 500
                    if transient and self.clock() - due < 48 * 3600:
                        delay = max(10, exc.retry_after or 0)
                        continue
            with self.lock:
                self.screen_expiry.pop(str(mid), None)
                self.persist()
            return

    def show_usage(self, thread, bound):
        """Remaining subscription quota as the page's 额度 sheet shows it: for the topic's agent (Pi on the
        Codex provider uses Codex's), or all supported accounts outside a session."""
        agents = ['claude', 'codex', 'agy']
        if bound:
            session = self.current(bound)
            agent = bound['agent']
            if agent == 'codebuddy':
                return self.notice(thread, 'CodeBuddy 没有接入额度查询（网页上也没有）。')
            if agent == 'pi':
                shown = dict(session)
                self.host.update_agent_status(shown, self.host.clean(self.host.capture(session['name'])))
                self.host.update_pi_turn(shown)
                provider = shown.get('model_provider')
                if provider != 'openai-codex':
                    return self.notice(thread, 'Pi 当前模型提供方「%s」没有接入额度查询。' % provider if provider
                                       else '没认出 Pi 当前模型的提供方，没查额度。')
            agents = ['codex' if agent == 'pi' else agent]
        message_id = self.say(thread, '正在读取额度…')
        dual_buttons = None
        dual_text = None
        if 'codex' in agents:
            import account_handoff, private_accounts
            if self.private or private_accounts.active_ref_if_exists(self.home):
                try:
                    mem = self.history.memory if self.private else private_actions.brain(self.home)
                    data = account_handoff.usage(self,session if bound else None,bound,memory=mem)
                except private_actions.Conflict as exc:
                    if agents == ['codex']:
                        return self.edit(message_id,telegram_format.escape(str(exc)))
                    data = None
                if data and data['paired']:
                    other = 'B' if data.get('active')=='A' else 'A'
                    dual_buttons = [[self.button('一键切到 '+other+'（全站）',kind='account',topic=thread,op='switch',slot=other)],
                                    [self.button('解绑账号 B',kind='account',topic=thread,op='unbind')]]
                    dual_text = telegram_format.escape('\n'.join(data['lines']))
                    if agents == ['codex']:
                        self.edit(message_id,dual_text,buttons=dual_buttons)
                        if data['card']:
                            self.recovery.show(thread,bound,force=True)
                        return
        lines = [dual_text if (agent == 'codex' and dual_text is not None) else self.usage_text(agent) for agent in agents]
        if bound and bound.get('quota'):
            lines.append(telegram_format.escape(bound['quota']['note']))
        self.edit(message_id, '\n\n'.join(lines), buttons=dual_buttons)

    def _format_account_login(self, res):
        parts = [telegram_format.escape(res.get('note') or '正在配对账号 B…')]
        if res.get('url') and res.get('code'):
            url = telegram_format.escape(res['url'])
            code = telegram_format.escape(res['code'])
            parts.append(f'授权链接：<a href="{url}">{url}</a>\n设备码（点按复制）：<code>{code}</code>')
        return '\n\n'.join(parts)

    def _render_account_login(self, thread, message_id, mem, res):
        if res.get('running'):
            buttons = [[self.button('刷新配对进度', kind='account', topic=thread, op='status')]]
            return self.edit(message_id, self._format_account_login(res), buttons=buttons)
        import private_accounts
        active = private_accounts.active_slot(mem)
        if active:
            other = 'B' if active == 'A' else 'A'
            buttons = [[self.button('一键切到 ' + other + '（全站）', kind='account', topic=thread, op='switch', slot=other)],
                       [self.button('解绑账号 B', kind='account', topic=thread, op='unbind')]]
            return self.edit(message_id, telegram_format.escape(res.get('note') or '账号 A、B 已配对完成。'), buttons=buttons)
        buttons = [[self.button('添加账号 B（设备码远程登录）', kind='account', topic=thread, op='add')]]
        return self.edit(message_id, telegram_format.escape(res.get('note') or '配对未完成，请重试。'), buttons=buttons)

    def show_account(self, thread, bound, args=''):
        import account_handoff
        mem = self.history.memory if self.private else private_actions.brain(self.home)
        arg = (args or '').strip().lower()
        if arg in ('a', 'b'):
            try:
                account_handoff.switch_all(self, arg.upper(), memory=mem, source=self, thread=thread)
            except private_actions.Conflict as exc:
                raise Refused(str(exc)) from None
            return
        if arg:
            return self.notice(thread, '用法：/account 查看与管理双账号，或 /account a / /account b 直接一键切号。')
        session = None
        if bound and bound.get('phase') == 'active':
            try:
                session = self.current(bound)
            except Refused:
                session = None
        message_id = self.say(thread, '正在读取账号状态…')
        try:
            data = account_handoff.usage(self, session, bound, memory=mem)
        except private_actions.Conflict as exc:
            return self.edit(message_id, telegram_format.escape(str(exc)))
        if data['paired']:
            other = 'B' if data.get('active') == 'A' else 'A'
            buttons = [[self.button('一键切到 ' + other + '（全站）', kind='account', topic=thread, op='switch', slot=other)],
                       [self.button('解绑账号 B', kind='account', topic=thread, op='unbind')]]
            self.edit(message_id, telegram_format.escape('\n'.join(data['lines'])), buttons=buttons)
            if data['card'] and bound:
                self.recovery.show(thread, bound, force=True)
            return
        if data.get('running'):
            return self._render_account_login(thread, message_id, mem, data)
        note = '当前为单账号模式（账号 A）。\n点下方按钮使用官方设备码（Device Code）远程登录账号 B：在手机或任意电脑浏览器打开链接并输入设备码即可（共两步：先 Codex，再 Pi，无需退出 A，也不用在 Mac 上操作）。'
        if data.get('note'):
            note += '\n\n上次状态：' + data['note']
        buttons = [[self.button('添加账号 B（设备码远程登录）', kind='account', topic=thread, op='add')]]
        return self.edit(message_id, telegram_format.escape(note), buttons=buttons)

    def usage_text(self, agent):
        title = self.host.AGENTS[agent]['label']
        try:
            data = model_catalogs.usage(agent, self.host.AGENTS[agent]['command'], Path.home())
        except RuntimeError as exc:  # the readers' messages are written for users
            return '<b>%s 额度</b>：没读到（%s）' % (title, telegram_format.escape(str(exc)[:200]))
        account = data.get('account_label')
        lines = ['<b>%s 账号额度</b>%s' % (title, '（%s）' % telegram_format.escape(account) if account else '')]
        now = self.clock()
        times = []
        for window in data['windows']:
            if agent == 'agy':
                lines.append('• %s额度：<b>%s</b> · %s' % (telegram_format.escape(window['label']),
                             telegram_format.escape(window['balance']), reset_text(window['reset_at'], now)))
                continue
            minutes = window['minutes']
            span = ('%d 天' % (minutes // 1440) if minutes % 1440 == 0 else
                    '%d 小时' % (minutes // 60) if minutes % 60 == 0 else '%d 分钟' % minutes)
            reset = window.get('reset_at')
            if agent=='codex' and type(reset) in (int,float) and now<reset<now+366*86400:
                times.append(span+'额度刷新：'+quota_resume.stamp(reset))
            left = ('%.1f' % min(100, max(0, 100 - window['used']))).rstrip('0').rstrip('.')
            lines.append('• %s额度：剩余 <b>%s%%</b> · %s' % (span, left, reset_text(window.get('reset_at'), now)))
        if not data['windows']:
            lines.append('暂无订阅额度数据。')
        if agent == 'codex':
            lines.append('剩余重置 %d 次' % data['reset_count'] if data.get('reset_count') is not None else '重置次数未返回')
            lines.extend(times)
        return '\n'.join(lines)

    def offer_options(self, thread, bound, kind):
        session = self.current(bound)
        if bound['agent'] == 'pi':
            with self.session_lock(session['name']):
                menu = self.host.handle_pi_picker(session['name'], kind, {'op': 'open'})
            return self.pi_menu(thread, bound, kind, menu)
        if kind == 'model':
            options = self.host.model_options(session)
            choices, current = options['models'], options['current'].get('model')
        elif bound['agent'] == 'agy':
            options = self.host.agy_options(session, 'effort')
            choices, current = options['efforts'], options['current']['effort']
            if not choices:
                return self.notice(thread, '当前模型没有可切换的推理档位。')
        else:
            options = self.host.codex_options(session) if bound['agent'] == 'codex' else self.host.models()[bound['agent']]
            shown = dict(session)  # the level the CLI shows now, read the way the page reads it
            self.host.update_agent_status(shown, self.host.clean(self.host.capture(session['name'])))
            choices, current = options['efforts'], shown.get('effort')
        rows = [[self.button(('✓ ' if choice['id'] == current else '') + choice['label'], kind='option', option=kind,
                             topic=thread, session=bound['session'], value=choice['id'], display=choice['label'])] for choice in choices[:24]]
        note = '只改这个会话，不动其他会话的默认值。' if kind == 'model' else options.get('effort_note', '')
        return self.say(thread, ('选模型' if kind == 'model' else '选档位') + '（%s）' % telegram_format.escape(note),
                        buttons=rows + [[self.button('取消', kind='dismiss')]])

    def pi_menu(self, thread, bound, kind, menu, message_id=None):
        rows = [[self.button(('✓ ' if item['current'] else '') + item['label'] + (' · ' + item['detail'] if item['detail'] and kind == 'model' else ''),
                             kind='pi', option=kind, topic=thread, session=bound['session'], op='select',
                             value=item['id'], display=item['label'])]
                for item in menu['options'][:20]]
        rows.append([self.button('上一页', kind='pi', option=kind, topic=thread, session=bound['session'], op='prev'),
                     self.button('下一页', kind='pi', option=kind, topic=thread, session=bound['session'], op='next'),
                     self.button('取消', kind='pi', option=kind, topic=thread, session=bound['session'], op='cancel')])
        text = ('Pi 模型' if kind == 'model' else 'Pi 思考档位') + (' %s' % menu['position'] if menu.get('position') else '') + '（只改这个会话）'
        if message_id:
            return self.edit(message_id, text, rows)
        return self.say(thread, text, buttons=rows)

    # ---- buttons ------------------------------------------------------------------------------------

    def handle_callback(self, thread, callback):
        job = self.private and str(callback.get('data','')).startswith('qj:')
        job_entry = private_controls.job_callback(self,thread,callback['data']) if job else None
        with self.lock:
            entry = self.buttons.get(callback.get('data'))
            if job:
                entry = job_entry
            elif self.private and str(callback.get('data','')).startswith('qh:'):
                entry = self.recovery.saved_button(thread,callback['data'])
            elif entry and entry[1]['kind'] not in ('key', 'screen'):  # these can be pressed again (↓ ↓ ↓); the rest act once
                del self.buttons[callback['data']]
        message_id = (callback.get('message') or {}).get('message_id')
        if entry is None or self.clock() - entry[0] > BUTTON_SECONDS:
            if job:
                return self.answer(callback,'建议已过期，请用 /tasks 看最新工作单。')
            if self.private and str(callback.get('data','')).startswith('qh:'):
                self.answer(callback,'建议已过期，请查看最新状态。')
                latest = self.topic(thread)
                if latest and latest.get('quota') and not latest.get('closed'):
                    self.recovery.show(thread,latest,force=True)
                return
            self.answer(callback, '按钮已过期，请重新发命令。')
            return
        payload = entry[1]
        kind = payload['kind']
        try:
            if payload.get('rev') and (self.topic(thread) or {}).get('rev') != payload['rev']:
                raise Refused('会话已经变了，请重新发命令。')
            if kind in ('conversation','conversations'):
                if payload['source'] != thread:
                    raise Refused('请在打开列表的话题操作。')
                self.answer(callback)
                if kind == 'conversations':
                    return self.conversations.show(thread,payload['into'],payload['query'],payload['page'],message_id)
                return self.conversations.select(payload)
            if kind == 'source':
                if (not self.private or thread != payload['source'] or message_id != payload['reply'][0]
                        or self.current(self.topic(thread)).get('run') != payload['run']):
                    return self.answer(callback, '出处已过期。')
                history_card.Card(self, thread, self.topic(thread), payload['ref'], None).render()
                return self.answer(callback)
            if kind == 'account':
                if payload.get('topic') != thread:
                    raise Refused('请在原话题点击账号按钮。')
                import account_handoff
                mem = self.history.memory if self.private else private_actions.brain(self.home)
                op = payload.get('op')
                if op == 'unbind' and payload.get('confirmed') is not True:
                    self.answer(callback)
                    return self.say(thread, '确认解绑账号 B 并恢复为单账号 A？已运行在 B 上的话题会在空闲时切回 A。',
                                    buttons=[[self.button('确认解绑', **payload, confirmed=True),
                                              self.button('取消', kind='dismiss')]])
                self.answer(callback)
                try:
                    if op == 'switch':
                        account_handoff.switch_all(self, payload['slot'], memory=mem, source=self, thread=thread)
                        return
                    if op == 'unbind':
                        account_handoff.unbind_all(self, memory=mem, source=self, thread=thread, confirmed=True)
                        return
                    if op in ('add', 'status'):
                        def push(st):
                            try:
                                self._render_account_login(thread, message_id, mem, st)
                            except telegram_api.TelegramError:
                                pass
                        res = account_handoff.usage(self, None, None, op, memory=mem, on_update=push if op == 'add' else None)
                        return self._render_account_login(thread, message_id, mem, res)
                    raise Refused('未知账号操作。')
                except private_actions.Conflict as exc:
                    raise Refused(str(exc)) from None
            if kind == 'tasks':
                bound = self.topic(thread)
                if not self.private or thread!=payload['source'] or not bound:
                    raise Refused('话题已变化，请重新打开。')
                source = self.current(bound) if bound['phase']=='active' else bound.get('anchor') or {}
                if source.get('dialog')!=payload['dialog']:
                    raise Refused('话题已变化，请重新打开。')
                self.answer(callback)
                try:
                    return private_controls.menu(self,thread,payload['dialog'],payload['body'],message_id)
                except private_actions.Conflict as exc:
                    raise Refused(str(exc)) from None
            if kind == 'skills':
                card = payload['card']
                if (not self.private or thread!=card.thread or card.message_id!=message_id
                        or payload['version']!=card.serial):
                    return self.answer(callback,'卡片已更新，请重新打开。')
                self.answer(callback)
                return card.render(payload['body'])
            if kind == 'history':
                card = payload['card']
                if (not self.private or thread != payload['source'] or message_id != card.message_id
                        or card.serial != payload['version']):
                    return self.answer(callback, '卡片已更新，请用最新按钮。')
                card.render(payload['action'])
                return self.answer(callback)
            if kind == 'inbox':
                bound = self.topic(thread)
                card = payload.get('card')
                if (not self.private or thread != payload['source'] or message_id != payload['message'][0]
                        or payload.get('run') != (bound or {}).get('run')
                        or card and (card.message_id != message_id or payload['version'] != card.version)):
                    return self.answer(callback, '卡片已更新，请重新打开。')
                if bound and self.current(bound)['run'] != payload['run']:
                    raise Refused('会话已变化。')
                self.answer(callback)
                return private_inbox.telegram(self,thread,bound,payload)
            if kind == 'memory':
                if payload.get('action') in ('global-review','global-memory'):
                    bound = self.topic(thread)
                    if not bound or self.current(bound)['run'] != payload.get('run'):
                        raise Refused('会话已变化。')
                    self.answer(callback)
                    return private_inbox.telegram(self,thread,bound,dict(menu=payload['action'][7:]))
                card = payload.get('card')
                if card and (message_id != card.message_id or payload['version'] != card.version):
                    return self.answer(callback, '卡片已更新，请用最新按钮。')
                self.answer(callback)
                return private_actions.telegram(self, thread, self.topic(thread), payload)
            if kind == 'recover':
                self.answer(callback)
                self.recovery.callback(thread, payload)
            elif kind == 'compact':
                self.answer(callback)
                self.native(thread, self.topic(thread), 'compact', payload['rev'], payload['token'])
            elif kind == 'dismiss':
                self.answer(callback)
                self.delete(message_id)
            elif kind == 'private-start':
                if (not self.private or thread != payload['source'] or self.clock() - entry[0] > 90
                        or not self.held.get(thread) or self.held[thread][-1]['message_id'] != payload['last']):
                    raise Refused('待发送消息已变化或过期，请重新发。')
                held = self.held.pop(thread)
                self.answer(callback, '正在新建…')
                target = self.new_session('pi', '', thread, message_id)
                if not target:
                    raise Refused('未找到新话题，请重新发。')
                self.handle_batch(target, held)
            elif kind == 'new':
                self.answer(callback, '正在新建…')
                project = str(self.home.resolve()) if payload['agent'] == 'agy' and getattr(self.host, 'AGY_WORK', False) else None
                self.new_session(payload['agent'], payload.get('nickname', ''), payload.get('topic'), message_id, project=project)
            elif kind == 'agy-project':
                if payload['source'] != thread or not self.host.AGY_WORK or self.clock() - entry[0] > 300:
                    return self.answer(callback, '项目选择已失效。')
                try:
                    same = os.path.samestat(Path(payload['project']).stat(), payload['directory'])
                except OSError:
                    same = False
                if not same:
                    raise Refused('项目目录已变化，请重新选择。')
                self.answer(callback, '正在新建…')
                self.new_session('agy', payload['nickname'], payload['topic'], message_id, project=payload['project'])
            elif kind == 'agy-file':
                bound = self.topic(thread)
                if not bound or not payload.get('rev') or self.clock() - entry[0] > 90:
                    raise Refused('回传确认已过期。')
                with self.session_lock(payload['session']):
                    session = self.current(bound)
                    if (not (session.get('agy_native') or self.private) or session.get('project') != payload['project']
                            or session['run'] != payload['run'] or bound['rev'] != payload['rev']
                            or self.file_scope(session) != payload['scope']):
                        raise Refused('回传目标已变化。')
                    self.answer(callback)
                    self.send_file(thread, payload['path'], payload['caption'], expected=payload['file'],
                                   native_pi=self.private and bool(session.get('native_pi')))
            elif kind == 'bind':
                self.answer(callback)
                self.bind_existing(payload['session'], payload['created'], message_id, payload.get('topic'), payload['run'])
            elif kind == 'screen':
                bound = self.topic(thread)
                if not bound or bound.get('closed') or bound['session'] != payload['session']:
                    self.answer(callback, '会话已经变了。')
                else:
                    self.answer(callback)
                    self.show_screen(thread, bound)
            elif kind == 'key':
                self.press(thread, payload, callback)
            elif kind == 'option':
                self.answer(callback, '切换中…')
                self.choose_option(thread, payload, message_id)
            elif kind == 'pi':
                self.answer(callback)
                self.choose_pi(thread, payload, message_id)
            elif kind == 'close':
                self.answer(callback)
                self.close(thread, payload, message_id)
        except Refused as exc:
            self.answer(callback, str(exc)[:190])
            self.notice(thread, str(exc))
        except RuntimeError as exc:  # the CLI did not do what was asked; the message is the host's, for users
            self.notice(thread, '没成功：%s' % str(exc)[:300])

    def answer(self, callback, text=None):
        try:
            self.client.call('answerCallbackQuery', {'callback_query_id': callback['id'], 'text': text})
        except telegram_api.TelegramError:
            pass  # the spinner on the button stops by itself

    def next_private_title(self):
        # Reserve before starting Pi: different topic queues can run /new concurrently.
        with self.lock:
            if self.stopped.is_set():
                raise Refused('服务正在重启，请稍后重试。')
            taken = {t['title'] for t in self.state['topics'].values() if t['phase'] != 'closed'}
            taken.update(self.creating_titles)
            number = 1
            while f'助手{number}号' in taken:
                number += 1
            title = f'助手{number}号'
            self.creating_titles.add(title)
            return title

    def new_session(self, agent, nickname, thread, message_id, *, project=None):
        if thread and (self.topic(thread) or {}).get('phase') not in (None, 'closed'):
            raise Refused('这个话题已经绑定了会话。')
        title = self.next_private_title() if self.private and not nickname.strip() else None
        with self.lock:
            if self.private:
                self.private_starts += 1
        name = None
        try:
            try:
                name = self.host.create_session(agent, title or nickname, **({'project': project} if project else {}))
            except (RuntimeError, ValueError) as exc:
                raise Refused('没建成：%s' % exc) from None
            with self.lock:
                self.creating.add(name)
            return self.set_up_session(agent, name, thread, message_id, title, project=project)
        finally:
            with self.lock:
                self.creating.discard(name)
                self.creating_titles.discard(title)
                if self.private:
                    self.private_starts -= 1

    def set_up_session(self, agent, name, thread, message_id, title, *, project=None):
        session = self.wait_for_session(name)
        if not title:
            title = '%s · %s' % ('AgentsBot' if self.private else self.host.AGENTS[agent]['label'], session['nickname'])
        if thread is None:
            thread = self.create_topic(title)
            if message_id:
                self.edit(message_id, '已新建 %s，到话题「%s」里说话。' % (telegram_format.escape(name), telegram_format.escape(title)))
        else:
            if message_id:
                self.delete(message_id)
            self.rename_topic(thread, title)
        self.bind(thread, name, session['created'] if session else 0, agent, title)
        work = (session and session.get('agy_native') and session.get('project')) or (agent == 'agy' and project)
        if work:
            self.say(thread, '工作目录：<code>%s</code>（已默认信任）。'
                     % telegram_format.escape(work))
        self.say(thread, '已连接 %s 会话 <code>%s</code>，直接在这里说话。\n%s' % (
            self.host.AGENTS[agent]['label'], telegram_format.escape(name),
            ('/memory 查看和审核私人记忆 · /review 复盘 · /agent 能力' if self.private else
             HELP_TOPIC + ('\n/login 登录 Google' if agent == 'agy' else ''))))
        held = None if self.private else self.held.pop(thread, None)
        if held:
            if not self.wait_for_agent(name, session['created']):
                self.notice(thread, '%s 没在 45 秒内启动好，刚才的消息没发；请用 /screen 看看。' % self.host.AGENTS[agent]['label'])
                return
            self.handle_batch(thread, held)
        return thread

    def wait_for_session(self, name):
        """create_session returns once tmux has the session; its creation time is what the binding checks."""
        for _ in range(20):
            try:
                return self.host.find_session(name)
            except KeyError:
                time.sleep(0.2)
        raise Refused('会话建好后又不见了（Agent 可能启动失败），请在网页或终端里看看。')

    def bind_existing(self, name, created, message_id, thread=None, run=None):
        try:
            session = self.host.find_session(name)
        except KeyError:
            raise Refused('这个会话已经不在了。') from None
        if (session['created'] != created or not session['agent'] or run and session['run'] != run
                or session.get('candidate') in self.recovery.candidates()):
            raise Refused('这个会话已经变了，请重新发 /sessions。')
        if any(t['session'] == name and t['created'] == created and not t.get('closed') for t in self.state['topics'].values()):
            raise Refused('它已经有话题了。')
        title = '%s · %s' % (session['agent_label'], session['nickname'])
        if thread is None:
            thread = self.create_topic(title)
            if message_id:
                self.edit(message_id, '已在话题「%s」里打开 %s。' % (telegram_format.escape(title), telegram_format.escape(name)))
        else:
            bound = self.topic(thread)
            if bound and not bound.get('closed'):
                raise Refused('这个话题已经连着别的会话了。')
            if message_id:
                self.delete(message_id)
            self.rename_topic(thread, title)
        self.bind(thread, name, created, session['agent'], title)
        reply = (self.observe(self.topic(thread)) or {}).get('reply') or {}  # starting/exited: none
        recent = ('\n最近一条答复：' + telegram_format.escape(reply['excerpt'])) if reply.get('excerpt') else ''
        self.say(thread, '已连接 %s 会话 <code>%s</code>。之后它每答完一轮，答复都会发到这里。%s' % (
            session['agent_label'], telegram_format.escape(name), recent))

    def create_topic(self, title):
        try:
            return self.call('createForumTopic', {'chat_id': self.user, 'name': title[:128]})['message_thread_id']
        except telegram_api.TelegramError as exc:
            raise Refused('建不了话题（%s）。请在 @BotFather 里给这个机器人打开 Threaded Mode。' % exc.summary()) from None

    def rename_topic(self, thread, title):
        try:
            self.call('editForumTopic', {'chat_id': self.user, 'message_thread_id': thread, 'name': title[:128]})
        except telegram_api.TelegramError:
            pass  # a topic the user named keeps its name

    def bind(self, thread, name, created, agent, title):
        topic = {'session': name, 'created': created, 'agent': agent, 'title': title, 'bound_at': self.now_ms(),
                 'last_reply': None, 'hinted': False, 'phase': 'active', 'rev': secrets.token_hex(12)}
        if self.private:
            topic['private'] = True
        with self.lock:
            self.state['topics'][str(thread)] = topic
        seen = self.observe(topic)
        if seen and seen.get('session'):
            self.remember_process(topic, seen['session'])
            self.recovery.track(topic, seen, topic['rev'])
        if seen and seen.get('reply'):
            topic['last_reply'] = seen['reply'].get('id')  # only answers from now on are sent here
        self.persist()

    def press(self, thread, payload, callback):
        bound = self.topic(thread)
        if not bound or bound.get('closed') or bound['session'] != payload['session']:
            self.answer(callback, '会话已经变了。')
            return
        session = self.current(bound)
        with self.session_lock(session['name']):
            session = self.current(bound)
            if session.get('agy_native'):
                result = self.host.agy_send_key(session, session['name'], payload['key'])
                if result.get('error'):
                    self.answer(callback, result['error'][:190])
                    self.refresh_menu(thread, bound)
                    return
            else:
                raw = self.host.screen(session['name'])
                if not menu_showing(self.host.clean(raw)) or self.host.input_box_open(raw, bound['agent']):
                    self.answer(callback, '菜单已经没了，没有按键。')
                    return
                self.host.send_keys(session['name'], payload['key'], pause=0)
        self.answer(callback, '已按 %s' % KEY_LABELS.get(payload['key'], payload['key']))
        time.sleep(0.6)
        self.refresh_menu(thread, bound)

    def choose_option(self, thread, payload, message_id):
        bound = self.topic(thread)
        if not bound or bound.get('closed') or bound['session'] != payload['session']:
            raise Refused('会话已经变了。')
        session = self.current(bound)
        with self.session_lock(session['name']):
            session = self.current(bound)
            if payload['option'] == 'model':
                self.host.set_model(session, payload['value'])
            else:
                self.host.set_effort(session, payload['value'])
        display = payload['display'] if payload['option'] == 'effort' or bound['agent'] == 'agy' else payload['value']
        self.edit(message_id, '已切换到 %s（只改这个会话）。' % telegram_format.escape(display))

    def choose_pi(self, thread, payload, message_id):
        bound = self.topic(thread)
        if not bound or bound.get('closed') or bound['session'] != payload['session']:
            raise Refused('会话已经变了。')
        session = self.current(bound)
        body = {'op': payload['op']}
        if payload['op'] == 'select':
            body['id'] = payload['value']
        with self.session_lock(session['name']):
            self.current(bound)
            result = self.host.handle_pi_picker(session['name'], payload['option'], body)
        if payload['op'] in ('prev', 'next'):
            return self.pi_menu(thread, bound, payload['option'], result, message_id)
        if payload['op'] == 'cancel':
            return self.edit(message_id, '已取消。')
        display = payload['display'] if payload['option'] == 'effort' else payload['value']
        self.edit(message_id, '已切换到 %s（只改这个会话）。' % telegram_format.escape(display))

    def close(self, thread, payload, message_id):
        bound = self.topic(thread)
        if not bound or bound.get('closed') or bound['session'] != payload['session']:
            raise Refused('会话已经变了。')
        session = self.current(bound)
        with self.session_lock(session['name']):
            self.close_bound(thread, bound, payload['rev'], message_id)

    # ---- sending to the agent ------------------------------------------------------------------------

    @contextlib.contextmanager
    def session_lock(self, name):
        lock = self.host.session_lock(name)
        if not lock.acquire(timeout=20):
            raise Refused('这个会话正在处理另一项操作（可能是网页那边），请稍后再试。')
        try:
            yield
        finally:
            lock.release()

    def remember_process(self, bound, session):
        with self.lock:
            if bound['phase'] != 'active' or not self.matches(bound, session):
                return
            if not bound.get('pane') or (not bound.get('run') and session.get('_agent_process')):
                project = {'project': session['project']} if session.get('agy_native') or self.private else {}
                self.change(bound, pane=session['pane'], run=session['run'] if session.get('_agent_process') else None,
                            **project)

    def current(self, bound):
        if bound['phase'] != 'active':
            raise Refused('这条消息没发给 Agent，请恢复会话后重发。')
        try:
            session = self.host.find_session(bound['session'])
        except KeyError:
            session = None
        if (not self.matches(bound, session) or not session.get('_agent_process')
                or session['dead'] or session['state'] == 'exited' or session['agent'] != bound['agent']):
            if self.matches(bound, session) and self.starting(session):
                raise Refused('Agent 还在启动，过几秒再发。')
            raise Refused('目标会话不在，消息没发给 Agent，请先检查会话。')
        self.remember_process(bound, session)
        return session

    def starting(self, session):
        return not session['dead'] and self.clock() - session['created'] < STARTING_SECONDS

    def wait_for_agent(self, name, created, timeout=45):
        """After /new: the agent's own process in the pane's foreground, so the first message reaches it."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                session = self.host.find_session(name)
            except KeyError:
                return False
            if session['created'] != created:
                return False
            if session['agent'] and session['state'] != 'exited' and session.get('_agent_process'):
                if session['agent'] == 'agy':
                    probe = self.host.ask_agy(session, 'ready' if session.get('agy_native') else 'status')
                    if (probe.get('ready') is True) if session.get('agy_native') else ('error' not in probe):
                        return True
                else:
                    return True
            time.sleep(0.5)
        return False

    def act(self, thread, bound, action, intent=None):
        session = self.current(bound)
        with self.session_lock(session['name']):
            session = self.current(bound)
            if intent:
                self.recovery.before_input(bound, intent)
            action(session)

    def handle_batch(self, thread, messages):
        bound = self.topic(thread) if thread else None
        if self.private and not bound:
            self.held[thread] = messages
            button = self.button('开始新对话并发送', kind='private-start', source=thread,
                                 last=messages[-1]['message_id'])
            return self.say(thread, '把这批 %d 条消息发到新的私人对话？（90 秒内）' % len(messages),
                            buttons=[[button]], reply_to=messages[0]['message_id'])
        if thread is None:
            return self.notice(None, '主聊天不连任何 Agent。发 /new 新建会话，或到已有会话的话题里说话。')
        if not bound:
            first = thread not in self.held
            self.held.setdefault(thread, []).extend(messages)
            if first:
                self.offer_agents(thread, into=thread)
            return None
        if bound.get('closed'):
            return self.notice(thread, self.ended_text(bound))
        revision, current = self.recovery.for_message(thread, bound, messages)
        chat_only = bound['agent'] == 'agy' and not current.get('agy_native')
        messages = sorted(messages, key=lambda m: m['message_id'])
        words, lines, attachments = [], [], []
        for message in messages:
            if chat_only and (message.get('photo') or message.get('document')
                              or not (message.get('text') or message.get('voice'))):
                self.notice(thread, 'Antigravity 支持文字和语音，不支持图片、文件等附件。', reply_to=message['message_id'])
                continue
            try:
                said, files = self.compose(thread, message, attachments)
            except Refused as exc:
                self.notice(thread, str(exc), reply_to=message['message_id'])
                continue
            if said:
                words.append(said)
            lines.extend(files)
        if not words and not lines:
            return None
        if not words:
            words = ['请看图片' if all(kind == 'image' for kind in attachments) else '请看文件']
        text = '\n\n'.join(words) + ''.join('\n' + line for line in lines)
        if not bound.get('hinted') and not chat_only:
            text = HINT + '\n' + text
        try:
            session = self.current(bound)
        except Refused as exc:
            return self.notice(thread, str(exc))
        body = {'text': text, 'id': 'tg:%d' % messages[0]['message_id'],
                'voice_session': {'agent': bound['agent'], 'created': bound['created']}}
        with self.session_lock(session['name']):
            if bound['rev'] != revision:
                raise Refused('会话已经变化，这条消息没发给 Agent。')
            target = self.current(bound)
            body['voice_session']['run'] = target['run']
            self.recovery.before_input(bound, 'send')
            self.sending(messages)
            status, result = self.host.deliver_message(session['name'], body)
        if status == 200:
            with self.lock:
                bound['hinted'] = True
            self.persist()
            self.react(messages[-1]['message_id'])
            if result.get('queued') == 1:
                self.notice(thread, '📥 已收到并排队，当前轮结束后自动发给 AGY。')
            return None
        if result.get('code') == 'VOICE_CHOICE_OPEN':
            return self.notice(thread, '没发出：Agent 正停在选择菜单上，先点菜单里的按钮，再重发。')
        if result.get('code') == 'VOICE_SESSION_CHANGED':
            return self.notice(thread, '会话已经变化，这条消息没发给 Agent。')
        return self.notice(thread, '没发出：%s' % result.get('error', status))

    def react(self, message_id):
        try:
            self.client.call('setMessageReaction', {'chat_id': self.user, 'message_id': message_id,
                                                    'reaction': [{'type': 'emoji', 'emoji': '👀'}]})
        except telegram_api.TelegramError:
            pass  # only a receipt mark

    def compose(self, thread, message, attachments):
        """One Telegram message as (the user's words, attachment lines). Pictures and files are saved like the
        page's uploads and named on their own "图片：/文件：<path>" line after the words, as the page does."""
        words = []
        quote = (self.private and history_card.quoted(self, message, thread)) or quoted(message, thread)
        if quote:
            words.append(quote)
        if message.get('text') or message.get('caption'):
            words.append(message.get('text') or message.get('caption'))
        lines = []
        if message.get('voice'):
            data = self.download(message['voice'])
            text = self.transcribe(data)
            if agy_login.looks_like_code(text):
                raise Refused(agy_login.PRIVATE)
            self.notice(thread, '🎤 ' + text, reply_to=message['message_id'])
            words.append(text)
        elif message.get('photo'):
            data = self.download(message['photo'][-1])
            lines.append('图片：' + self.host.save_upload(data, self.host.image_type(data) or 'jpg'))
            attachments.append('image')
        elif message.get('document'):
            data = self.download(message['document'])
            kind = self.host.image_type(data)
            lines.append(('图片：' if kind else '文件：') + self.host.save_upload(data, kind, message['document'].get('file_name') or ''))
            attachments.append('image' if kind else 'file')
        elif not message.get('text'):
            raise Refused('这种消息（贴纸、视频、位置等）发不了，只支持文字、语音、图片和文件。')
        return '\n'.join(words).strip(), lines

    def download(self, item):
        if (item.get('file_size') or 0) > min(TELEGRAM_DOWNLOAD_LIMIT, self.host.UPLOAD_LIMIT):
            raise Refused('文件超过 20 MB，Telegram 机器人收不了，请在网页里发。')
        info = self.call('getFile', {'file_id': item['file_id']})
        if not info.get('file_path'):
            raise Refused('Telegram 没给出这个文件的下载地址。')
        try:
            return self.client.download(info['file_path'], min(TELEGRAM_DOWNLOAD_LIMIT, self.host.UPLOAD_LIMIT))
        except telegram_api.TelegramError as exc:
            self.failed(exc)
            raise Refused('文件下载失败（%s），请重发。' % exc.kind) from None

    def transcribe(self, data):
        config = voice_transcription.configuration(self.host.DATA)
        if not config:
            raise Refused('这台 Mac 没有配置本地语音转写，请打字。')
        if not self.host.voice_lock.acquire(timeout=VOICE_WAIT):
            raise Refused('正在转写别的录音，等了 %d 秒还没轮到，请重发这条语音。' % VOICE_WAIT)
        start = time.monotonic()
        try:
            text = voice_transcription.transcribe(data, config)
            print('telegram voice %.2fs ok' % (time.monotonic() - start), flush=True)
            return text
        except voice_transcription.VoiceError as exc:
            print('telegram voice %.2fs %s' % (time.monotonic() - start, exc.code), flush=True)
            raise Refused(str(exc).replace('请使用 Safari 或 Chrome 重新录制', '请重新录一条')) from None
        finally:
            self.host.voice_lock.release()

    # ---- watching the sessions -----------------------------------------------------------------------

    def thread_for(self, bound):
        with self.lock:
            return next((int(k) for k, v in self.state['topics'].items() if v is bound), None)

    def ended_text(self, bound):
        reason = (bound or {}).get('ended') or ''
        return '这个话题的会话已结束%s。发 /sessions 找回归档，或 /new 新建。' % ('（%s）' % reason if reason else '') if bound else \
            '这个话题没有连着会话。在这里发 /new 新建一个接上。'

    def end(self, thread, reason, announce=True):
        """Unbinds the topic; True when this call did it."""
        if thread is None:
            return False
        with self.lock:
            bound = self.topic(thread)
            if not bound or bound.get('closed'):
                return False
            fields = dict(closed=True, phase='closed', rev=secrets.token_hex(12), ended=reason or '话题已删除',
                          anchor=None, interrupted=None, operation=None, sending=None,quota=None)
            if reason == '已关闭':
                self.conversations.close(bound, fields)
            else:
                self.change(bound, **fields)
            live = self.live.pop(str(thread), {})
        if live.get('progress'):
            self.delete(live['progress'])
            self.forget_progress(bound)
        if live.get('menu'):
            self.delete(live['menu'])
        if announce and reason:
            self.notice(thread, '会话已结束：%s。在这里发 /new 可以新建一个接上。' % reason)
        return True

    def drop_topic(self, thread):
        """Deletes the topic; False when Telegram would not."""
        try:
            self.call('deleteForumTopic', {'chat_id': self.user, 'message_thread_id': thread})
            return True
        except telegram_api.TelegramError as exc:
            return 'thread not found' in (exc.description or '')  # the user deleted it already

    def forget_progress(self, bound):
        with self.lock:
            bound.pop('progress', None)
        self.persist()

    def clear_stale_progress(self):
        """A "running" message left by the previous process would never update; it goes."""
        with self.lock:
            stale = [(bound, bound['progress']) for bound in self.state['topics'].values() if bound.get('progress')]
        for bound, message_id in stale:
            self.delete(message_id)
            self.forget_progress(bound)

    def observe(self, bound):
        """{'session', 'raw', 'working', 'reply'} for a bound session now, None when it is gone or replaced, or
        {'unknown': True} when tmux could not be asked."""
        try:
            rows = self.host.list_sessions(bound['session'])
        except (RuntimeError, subprocess.SubprocessError):
            return {'unknown': True}
        session = next((row for row in rows if row['name'] == bound['session']), None)
        if (session and bound.get('pane') == session.get('pane') and not session.get('_agent_process')
                and not session.get('dead') and session.get('state') == 'unknown' and bound.get('run')):
            return {'unknown': True}  # a failed process lookup isn't evidence that the pane was replaced
        if not self.matches(bound, session):
            return None
        if not session.get('_agent_process') or session['dead'] or session['state'] == 'exited' or session['agent'] != bound['agent']:
            return {'session': session, 'starting': True} if self.starting(session) else {'session': session, 'exited': True}
        raw = self.host.screen(session['name'])
        pi_finals = None
        if bound['agent'] == 'pi':
            pi_finals = self.host.update_pi_turn(session, full=True)
            reply, working = session.get('reply'), self.host.pi_working(session, raw)
        elif bound['agent'] == 'agy':
            reply, working = self.host.update_agy_turn(session, full=True)
            if session.get('agy_native'):
                pi_finals = session.pop('_agy_finals', None)
        else:
            reply, working = reply_status.native_status(bound['agent'], session['_agent_process'], self.home,
                                                        full=True, activity_target=session)
            if working is None or working and self.recovery.stale_busy(session['run']):
                working = self.host.busy(raw, bound['agent'])
        return {'session': session, 'raw': raw, 'working': bool(working), 'reply': reply, 'pi_finals': pi_finals}

    def next_pi_reply(self, bound, seen):
        """Drain oldest first, one per poll so other topics still run and each send rechecks the binding."""
        pending = []
        cutoff = max(bound['bound_at'], self.now_ms() - REPLY_MAX_AGE)
        for reply, followed in seen['pi_finals'] or ():
            if reply['id'] == bound['last_reply']:
                # Older bindings have an ID only. Recover its time while it is still on this branch.
                if reply['at'] and not bound.get('last_reply_at'):
                    with self.lock:
                        if reply['id'] == bound['last_reply']:
                            self.change(bound, last_reply_at=reply['at'])
                            print('telegram: pi_cursor_restored=1 pending=%d' % len(pending), flush=True)
                return pending[-1] if pending else None
            if reply['at'] is None or reply['at'] < cutoff:
                break
            # Pi finals are already stop records on the active branch. Do not wait on a TUI spinner.
            # AGY shares the ordered drain but still requires its own completion check.
            if bound['agent'] == 'pi' or followed or not seen['working']:
                pending.append(reply)
        # A fork or a bounded native history window can remove the cursor. Use time only then.
        last_at = bound.get('last_reply_at') or 0
        return next((r for r in reversed(pending) if r['at'] > last_at), None)

    def watch(self):
        adopted_at = 0
        while not self.stopped.is_set():
            if time.monotonic() - adopted_at >= ADOPT_EVERY:
                adopted_at = time.monotonic()
                try:
                    self.adopt()
                except Exception as exc:
                    print('telegram: %s at %s while opening topics for new sessions' % (type(exc).__name__, where(exc)), flush=True)
            with self.lock:
                topics = [(int(k), v) for k, v in self.state['topics'].items() if not v.get('closed')]
            for thread, bound in topics:
                try:
                    self.watch_topic(thread, bound)
                except telegram_api.TelegramError:
                    pass  # counted by call(); tried again next round
                except Exception as exc:  # one session's trouble must not stop the others
                    print('telegram: %s at %s while watching a session' % (type(exc).__name__, where(exc)), flush=True)
            self.stopped.wait(WATCH_SECONDS)

    def adopt(self):
        """Agent sessions started on the page or in a terminal (after this was first turned on) get a topic
        of their own, once: a topic the user deleted or closed is not made again."""
        now = self.clock()
        with self.lock:
            since = self.state.get('adopt_since')
            if since is None:
                since = self.state['adopt_since'] = int(now)
                self.persist()
            known = {(t['session'], t['created']) for t in self.state['topics'].values()}
            creating = set(self.creating)
        for session in self.recovery.visible(self.host.list_sessions()):
            # A trust prompt can outlast ADOPT_AFTER. Let /new finish creating its own topic.
            with self.lock:
                if self.private_starts:
                    return
            key = (session['name'], session['created'])
            if (not session['agent'] or session['dead'] or session['state'] == 'exited' or key in known
                    or session['name'] in creating or session['created'] < since or now - session['created'] < ADOPT_AFTER
                    or self.adopt_retry.get(key, 0) > now):
                continue
            try:
                self.bind_existing(session['name'], session['created'], None)
            except (Refused, telegram_api.TelegramError) as exc:
                self.adopt_retry[key] = now + ADOPT_RETRY
                print('telegram: no topic for a new session yet (%s)' % (exc.summary() if isinstance(exc, telegram_api.TelegramError) else 'refused'), flush=True)

    def watch_topic(self, thread, bound):
        if bound['phase'] != 'active':
            if bound['phase'] == 'offline':
                self.recovery.show(thread, bound)
            return
        revision = bound['rev']
        seen = self.observe(bound)
        if bound['rev'] != revision:
            return
        if seen is None or seen.get('exited'):
            return self.disconnected(thread, bound)
        self.missing.discard(revision)
        if seen.get('unknown') or seen.get('starting'):
            return
        self.remember_process(bound, seen['session'])
        self.recovery.track(bound, seen, revision)
        if bound['rev'] != revision:
            return
        if bound.get('interrupted') or bound.get('sending'):
            self.recovery.show(thread, bound)
        live = self.live.setdefault(str(thread), {})
        now = time.monotonic()
        session = seen['session']
        if session.get('agy_warning') or (session.get('agy_unavailable') and not self.starting(session)):
            if not (session.get('agy_warning') and (bound.get('interrupted') or bound.get('quota'))):
                err_note = (bound.get('anchor') or {}).get('error_note') if session.get('agy_warning') else None
                warning_text = (err_note + '。' + session['activity']) if err_note else session.get('activity')
                if live.get('warning') != warning_text:
                    self.notice(thread, warning_text)
                    live['warning'] = warning_text
        else:
            live.pop('warning', None)
        ordered = bound['agent'] == 'pi' or session.get('agy_native')
        reply = (self.next_pi_reply(bound, seen) if ordered else seen['reply']) or {}
        fresh = reply.get('id') and reply.get('id') != bound.get('last_reply') and reply.get('text')
        if fresh and now >= live.get('retry_at', 0):
            if reply.get('at') and self.now_ms() - reply['at'] > REPLY_MAX_AGE:
                bound['last_reply'] = reply['id']
                self.persist()
            else:
                try:
                    if reply.get('error'):
                        self.notice(thread, reply['text'])
                    elif bound['agent'] == 'agy' or self.private:
                        if seen['session'].get('agy_native') or self.private:
                            body, files = telegram_format.extract_send_files(reply['text'])
                            links = reply.get('citations') if self.private else None
                            address = [None]
                            buttons = [[self.button(('看原话 #' if r['ref'].startswith('pi:') else '看资料 #') + r['code'],
                                                    kind='source', source=thread, rev=revision,
                                                    run=seen['session']['run'], ref=r, reply=address)]
                                       for r in links or []]
                            if buttons:
                                self.push_reply(thread, body, allow_files=False, citations=(buttons, address))
                            else:
                                self.push_reply(thread, body, allow_files=False)
                            for path, caption in files[:telegram_format.MAX_FILES]:
                                self.offer_file(thread, bound, revision, path, caption)
                        else:
                            self.push_reply(thread, reply['text'], allow_files=False)
                    else:
                        self.push_reply(thread, reply['text'])
                except telegram_api.TelegramError:
                    live['retries'] = live.get('retries', 0) + 1
                    live['retry_at'] = now + min(2 ** live['retries'], 60)
                    return None
                live.pop('retries', None)
                with self.lock:
                    if bound['rev'] != revision:
                        return
                    fields = {'last_reply': reply['id']}
                    if ordered or reply.get('at'):
                        fields['last_reply_at'] = reply['at']
                    self.change(bound, **fields)
                age = self.now_ms() - reply['at'] if reply.get('at') else None
                print('telegram: reply=1 agent=%s age_ms=%s' % (bound['agent'], age), flush=True)
                if self.private:
                    proposals = private_actions.brain(self.home).preview(session['dialog'])['pending']
                    unseen = [p['id'] for p in proposals if p['id'] not in bound.get('offered', ())]
                    if unseen:
                        private_actions.telegram(self, thread, bound, dict(source=thread, rev=revision),
                                                pending_only=True)
                badges = getattr(self.host, 'badges', None)
                if badges and reply.get('scope') and reply.get('at'):
                    badges.read_everywhere(push_badge.session_key(seen['session']), [reply['scope'], reply['id'], reply['at']])
                if live.get('progress') and not (ordered and seen['working']):
                    self.delete(live.pop('progress'))
                    self.forget_progress(bound)
        if seen['working']:
            live.pop('idle_since', None)
            self.progress(thread, bound, live, seen, now)
        elif live.get('progress'):
            live.setdefault('idle_since', now)
            if now - live['idle_since'] >= NO_REPLY_GRACE:
                if bound.get('quota') or bound.get('interrupted'):
                    self.delete(live.pop('progress'))
                else:
                    self.edit(live.pop('progress'), '⏹ 这一轮结束了，没有新的答复（可能被打断）。')
                live.pop('idle_since', None)
                self.forget_progress(bound)
        if (bound['agent'] != 'agy' or session.get('agy_native')) and bound['phase'] == 'active':
            self.update_menu(thread, bound, seen['raw'], live, session=session)
        return None

    def progress(self, thread, bound, live, seen, now):
        session = seen['session']
        if now < live.get('throttled', 0):
            return
        agy_waiting = bool(session.get('agy_native')
                           and (session.get('agy_review') or self.host.agy_choice_menu(seen['raw'])))
        waiting = agy_waiting or (bound['agent'] != 'agy' and menu_showing(seen['raw'])
                                  and not self.host.input_box_open(seen['raw'], bound['agent']))
        # Tool events describe intermediate attempts, not the outcome of the user's task.
        cancelling = session.get('activity') == '正在取消' or (bound.get('cancelled') and self.host.cancelling(bound))
        label = '等待你确认' if agy_waiting else '等待你选择' if waiting else '正在取消' if cancelling else '运行中'
        preview = session.get('draft_answer', '')
        since = session.get('activity_at')
        changed = (label, preview, since) != live.get('detail')
        current = live.get('progress')
        if current and now - live['edited'] < (3 if changed else PROGRESS_EVERY):
            return
        if not current or since and since != live.get('since'):
            live['since'] = since
            live['started'] = now - max(0, (self.now_ms() - since) / 1000) if since else now
        text = '⏳ ' + label
        if current or since:
            text += ' · ' + elapsed(now - live['started'])
        if preview:
            text += '\n生成中（预览）\n' + preview
        # Progress is disposable. Never sleep for a flood wait, retry an old frame or reuse the final message.
        if not current:
            live['progress_buttons'] = [[self.button('看屏幕', kind='screen', session=bound['session'])]]
        params = {'chat_id': self.user, 'text': text, 'link_preview_options': {'is_disabled': True},
                  'reply_markup': {'inline_keyboard': live['progress_buttons']}}
        if current:
            params['message_id'] = current
        else:
            params['message_thread_id'] = thread
        try:
            result = self.client.call('editMessageText' if current else 'sendMessage', params,
                                      lane='progress', timeout=3)
        except telegram_api.TelegramError as exc:
            live['throttled'] = now + max(3, exc.retry_after or 0)
            if 'thread not found' in exc.description.lower():
                self.end(thread, None)
            elif current and 'message to edit not found' in exc.description.lower():
                live.pop('progress', None)
                self.forget_progress(bound)
            print('telegram: progress=0 status=%s' % exc.status, flush=True)
            return
        if not current:
            live['progress'] = result['message_id']
            with self.lock:
                bound['progress'] = live['progress']
                self.persist()
        if not current or changed:
            print('telegram: progress=1 agent=%s preview=%d' % (bound['agent'], bool(preview)), flush=True)
        live.update(edited=now, detail=(label, preview, since))

    def update_menu(self, thread, bound, raw, live, session=None):
        if bound['agent'] == 'agy':
            if not (session and session.get('agy_native')):
                return
            text = self.host.agy_display(session, self.host.clean(raw))
            showing = bool(session.get('agy_review') or self.host.agy_choice_menu(raw))
            lines = AGY_MENU_LINES
            header = 'Antigravity 需要你确认'
            how = '点按钮直接确认或取消（数字键直选，或 ↑↓ 移到选项后点回车）'
            rows = MENU_KEYS
        else:
            text = self.host.clean(raw)
            showing = (menu_showing(text) and not self.host.input_box_open(raw, bound['agent'])
                       and not any(prompt in text for prompt in self.host.TRUST_PROMPTS))
            lines = MENU_LINES
            header = 'Agent 在等你选'
            # CodeBuddy's menus ignore digit keys (2026-12-06, v2.187): arrows and Enter only.
            rows = MENU_KEYS[1:] if bound['agent'] == 'codebuddy' else MENU_KEYS
            how = '用 ↑↓ 移到选项，再按回车' if bound['agent'] == 'codebuddy' else '点按钮就是在终端里按那个键'
        if showing:
            tail = '\n'.join(text.split('\n')[-lines:])
            key = hashlib.sha1(tail.encode()).hexdigest()
            if key == live.get('menu_key'):
                return
            markup = '<b>%s</b>\n%s\n%s：' % (header, telegram_format.code_blocks(tail.split('\n'), '')[-1][0], how)
            buttons = [[self.button(KEY_LABELS.get(k, k), kind='key', key=k, session=bound['session']) for k in row] for row in rows]
            if live.get('menu'):
                self.edit(live['menu'], markup, buttons)
            else:
                live['menu'] = self.say(thread, markup, buttons=buttons)
            live['menu_key'] = key
        elif live.get('menu'):
            self.edit(live.pop('menu'), '（菜单已处理）')
            live.pop('menu_key', None)

    def refresh_menu(self, thread, bound):
        live = self.live.setdefault(str(thread), {})
        try:
            session = self.current(bound) if bound['agent'] == 'agy' else None
            if session and session.get('agy_native'):
                self.host.update_agy_turn(session)
            raw = self.host.screen(bound['session'])
        except (RuntimeError, Refused):
            return
        if bound['agent'] != 'agy' or (session and session.get('agy_native')):
            self.update_menu(thread, bound, raw, live, session=session)

    def push_reply(self, thread, text, *, allow_files=True, citations=None):
        body, files = telegram_format.extract_send_files(text) if allow_files else (text, [])
        messages = telegram_format.chunks(body) if body else []
        visible = messages[:REPLY_MESSAGES]
        for i, (markup, plain) in enumerate(visible):
            if citations and i == len(visible)-1:
                buttons, address = citations
                address[0] = self.say(thread, markup, plain=plain, buttons=buttons)
            else:
                self.say(thread, markup, plain=plain)
        if len(messages) > REPLY_MESSAGES:
            name = 'reply-%s.md' % time.strftime('%m%d-%H%M%S')
            self.call('sendDocument', {'chat_id': self.user, 'message_thread_id': thread,
                                       'caption': '答复太长，前 %d 段在上面，全文见文件。' % REPLY_MESSAGES},
                      files={'document': (name, body.encode())})
        for path, caption in files[:telegram_format.MAX_FILES]:
            self.send_file(thread, path, caption)
        if len(files) > telegram_format.MAX_FILES:
            self.notice(thread, '一轮最多回传 %d 个文件，其余 %d 个没发。' % (telegram_format.MAX_FILES, len(files) - telegram_format.MAX_FILES))

    def file_scope(self, session):
        if self.private:
            return self.host.recovery.pi_identity(self.host, session['name'])[1]
        return self.host.ask_agy(session, 'identity').get('scope')

    def offer_file(self, thread, bound, revision, path, caption):
        if bound['phase'] != 'active' or revision != bound['rev']:
            return
        project = bound.get('project')
        try:
            session = self.current(bound)
            info = agy_file(project, path, native_pi=self.private and bool(session.get('native_pi')))
            identity = {'scope': self.file_scope(session)}
        except (ValueError, Refused) as exc:
            return self.notice(thread, '未回传：%s。' % exc)
        if not identity.get('scope') or bound['rev'] != revision:
            return self.notice(thread, '未回传：无法确认原对话。')
        button = self.button('确认回传', kind='agy-file', session=bound['session'], rev=revision,
                             run=bound['run'], scope=identity['scope'], project=project, path=path,
                             caption=caption, file=info)
        self.say(thread, '回传这个项目文件？（90 秒内有效）\n<code>%s</code> · %d 字节' %
                 (telegram_format.escape(path), info.st_size), buttons=[[button, self.button('算了', kind='dismiss')]])

    def send_file(self, thread, path, caption, *, expected=None, native_pi=False):
        name = os.path.basename(path) or 'file'
        try:
            if expected:
                agy_file(self.topic(thread).get('project'), path, native_pi=native_pi)
            data = read_outgoing(path, expected=expected)
        except ValueError as exc:
            self.notice(thread, '没发送 %s：%s。' % (name, exc))
            return
        params = {'chat_id': self.user, 'message_thread_id': thread, 'caption': caption[:1024] or None}
        picture = self.host.image_type(data) in ('png', 'jpg', 'webp') and len(data) <= 10 * 1024 * 1024
        try:
            if picture:
                self.call('sendPhoto', params, files={'photo': (name, data)}, timeout=120)
            else:
                self.call('sendDocument', params, files={'document': (name, data)}, timeout=120)
        except telegram_api.TelegramError as exc:
            if picture and exc.kind == 'api' and exc.status == 400:
                self.call('sendDocument', params, files={'document': (name, data)}, timeout=120)
            else:
                self.notice(thread, '%s 没发出去（%s）。' % (name, exc.kind))


def reset_text(reset_at, now):
    """The page's usageResetText, in Python."""
    if type(reset_at) not in (int, float) or reset_at <= 0:
        return '刷新时间未提供'
    if reset_at <= now:
        return '已到刷新时间'
    minutes = int((reset_at - now) // 60)
    if minutes == 0:
        return '距离刷新不足 1 分钟'
    parts = [('%d 天' % (minutes // 1440)) if minutes // 1440 else '', ('%d 小时' % (minutes // 60 % 24)) if minutes // 60 % 24 else '',
             ('%d 分钟' % (minutes % 60)) if minutes % 60 else '']
    return '距离刷新 ' + ' '.join(part for part in parts if part)


def where(exc):
    """file:line where an exception was raised: enough to find a bug, without its message (which may quote
    what the user sent)."""
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    return '%s:%d' % (os.path.basename(frame.filename), frame.lineno)


def thread_of(message):
    """The topic a message is in, None for the main chat (is_topic_message marks a topic, in a private chat too)."""
    thread = message.get('message_thread_id')
    return thread if message.get('is_topic_message') and isinstance(thread, int) and thread > 0 else None


def menu_showing(text):
    """A pick-one list at the bottom of the pane, told by its key footer."""
    return any(MENU_FOOTER.search(line) for line in text.rstrip().split('\n')[-8:])


def command_of(message):
    """('name', 'args') for '/name@bot args', ('', '') for anything else."""
    text = message.get('text') or ''
    match = re.match(r'^/([A-Za-z0-9_]{1,32})(?:@\w+)?(?:\s+(.*))?$', text, re.S)
    return (match.group(1).lower(), (match.group(2) or '').strip()) if match else ('', '')


def batchable(message):
    return not command_of(message)[0]


def quoted(message, thread):
    """What the user replied to or quoted, as Markdown quote lines in front of their message."""
    if message.get('quote', {}).get('text'):
        text = message['quote']['text']
    else:
        replied = message.get('reply_to_message') or {}
        # In a topic every message "replies" to the topic's creation notice.
        if not replied or replied.get('message_id') == thread or any(k.startswith('forum_topic_') for k in replied):
            return ''
        text = replied.get('text') or replied.get('caption') or ''
    if not text.strip():
        return ''
    author = '你（Agent）之前的答复' if ((message.get('reply_to_message') or {}).get('from') or {}).get('is_bot') else '我之前的消息'
    text = text[:QUOTE_LIMIT] + ('…' if len(text) > QUOTE_LIMIT else '')
    return '> 引用%s：\n' % author + '\n'.join('> ' + line for line in text.split('\n'))


def elapsed(seconds):
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return (f'{hours}小时' if hours else '') + (f'{minutes}分' if hours or minutes else '') + f'{seconds}秒'


def agy_web_url(port):
    """Only this server's verified Tailscale HTTPS route, never an upstream authorization URL."""
    try:
        # Without TERM under launchd, the macOS app can try to open its GUI and exit 0 with non-JSON.
        result = subprocess.run([TAILSCALE, 'serve', 'status', '--json'], env={**os.environ, 'TAILSCALE_BE_CLI': '1'},
                                capture_output=True, timeout=5, check=True)
        routes = json.loads(result.stdout).get('Web', {})
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} agy login https_route=0 error={type(exc).__name__}', flush=True)
        return None
    for host, route in routes.items():
        proxy = route.get('Handlers', {}).get('/', {}).get('Proxy')
        if (proxy in (f'http://127.0.0.1:{port}', f'http://localhost:{port}')
                and re.fullmatch(r'[\w.-]+\.ts\.net:\d+', host)):
            print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login https_route=1', flush=True)
            return 'https://' + host + '/'
    print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy login https_route=0 error=no_matching_proxy', flush=True)
    return None


def start(host):
    """Claim the work Bot first. A second token can never poll for that identity."""
    def configured(private, reserved=None):
        prefix = PERSONAL if private else ''
        service = 'agentsbot-telegram' if private else KEYCHAIN_SERVICE
        try:
            config = host.load(prefix + CONFIG, None)
            if config is None:
                return None
            user = int(config['allowed_user_id'])
            proxy = telegram_api.parse_proxy(config.get('proxy'))
            token = load_token(service) if private else load_token()
            if not token:
                host.save(prefix + STATUS, {'enabled': False, 'reason': 'no token'})
                return None
            ident = int(token.partition(':')[0])
            if private and (not reserved or reserved.expected_id == ident or reserved.user != user
                            or config.get('bot_id') != ident):
                host.save(prefix + STATUS, {'enabled': False, 'reason': '需要同一用户的独立 Bot'})
                return None
            b = Bridge(host, telegram_api.Client(token, proxy), user, private=private, expected_id=ident)
            b.mark(enabled=True, started_at=b.now_ms())
            return b
        except (OSError, KeyError, TypeError, ValueError):
            print('telegram: invalid configuration or state: %s' % (prefix + CONFIG), flush=True)
            return None

    work = configured(False)
    if not work:
        return None
    channels = Channels(host, work)
    threading.Thread(target=work.start, daemon=True, name='telegram-poll').start()

    def personal():
        bot = configured(True, work)
        if bot:
            channels.personal = bot
            bot.start()
    threading.Thread(target=personal, daemon=True, name='assistant-poll').start()
    return channels
