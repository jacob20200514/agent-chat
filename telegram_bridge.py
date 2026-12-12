"""Agent Chat's Telegram side: a private chat with one bot, where each topic is one tmux session.

The main chat (no topic) is the control panel: /new starts an agent session in a new topic, /sessions opens a
running one in a topic. In a topic, text, pictures, files and voice messages go to that session's agent; when
the agent answers, the reply's full text comes back to the topic. The page and Telegram drive the same tmux
sessions, through the same per-session locks, so the two never interleave keys.

Only agents: a topic never types into a shell. Before every send the session must still be the one the topic
was bound to (name and creation time), with that agent in the foreground; otherwise the topic is ended.
Only the one Telegram user in DATA/telegram.json is served, in a private chat; everything else is dropped.
Nothing that can carry the bot token (request URLs) and no message text, transcript or file path is logged.
"""
import contextlib
import hashlib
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

import model_catalogs
import push_badge
import reply_status
import telegram_api
import telegram_format
import voice_transcription

CONFIG = 'telegram.json'           # {"allowed_user_id": 123, "proxy": "http://127.0.0.1:1082"}, written by hand
STATE = 'telegram-state.json'      # the bridge's own: update offset and topic bindings
STATUS = 'telegram-status.json'    # for `agentchat status`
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
MENU_LINES = 18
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
             '/sessions 列出正在运行的会话，在 TG 里打开\n'
             '/usage 看 Claude、Codex 剩余额度\n'
             '在话题里直接说话就是发给那个 Agent；文字、语音、图片、文件都可以。')
HELP_TOPIC = ('/cancel 打断（按 Esc）\n/clear 开新对话\n/screen 看终端最后 %d 行\n'
              '/model 切模型 · /effort 切档位（只改这个会话）\n/usage 看剩余额度\n/close 关掉这个会话' % SCREEN_LINES)
MENU_KEYS = [['1', '2', '3', '4', '5'], ['Up', 'Down', 'Space', 'Enter', 'Escape']]
KEY_LABELS = {'Up': '↑', 'Down': '↓', 'Space': '空格', 'Enter': '回车', 'Escape': 'Esc'}

HOME = Path.home()
# Files an agent may not send to Telegram, even when asked to: this is a guard against mistakes, not a sandbox
# (the agents run with full permissions).
BLOCKED_DIRS = [HOME / '.ssh', HOME / '.gnupg', HOME / 'Library/Keychains', HOME / '.aws', HOME / '.config/op',
                HOME / '.config/gh', HOME / '.docker', HOME / '.kube', HOME / '.password-store']
BLOCKED_FILES = [HOME / '.netrc', HOME / '.npmrc', HOME / '.pypirc', HOME / '.git-credentials',
                 HOME / '.codex/auth.json', HOME / '.claude/.credentials.json', HOME / '.claude.json']
BLOCKED_NAME = re.compile(r'(^\.env(\..+)?$|credential|secret|passw(or)?d|\.pem$|\.key$|\.p12$|\.pfx$|\.keystore$|'
                          r'\.jks$|\.kdbx$|keychain|^id_(rsa|dsa|ecdsa|ed25519)|token.*\.(json|txt|env)$|^token$)', re.I)
ENV_TEMPLATE = re.compile(r'^\.env\.(example|sample|template)$', re.I)


def load_token():
    """The bot token from the login keychain, or None when it is not there or not shaped like one."""
    try:
        result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', KEYCHAIN_SERVICE,
                                 '-a', KEYCHAIN_ACCOUNT, '-w'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    token = result.stdout.strip()
    return token if result.returncode == 0 and TOKEN_SHAPE.fullmatch(token) else None


def blocked_path(path):
    """Why the file must not go to Telegram, or ''. Checks the path as written and as resolved."""
    for candidate in {Path(os.path.abspath(path)), Path(os.path.realpath(path))}:
        name = candidate.name
        if BLOCKED_NAME.search(name) and not ENV_TEMPLATE.fullmatch(name):
            return '文件名像密钥或凭据'
        for folder in BLOCKED_DIRS + [HOME / '.agent-chat']:
            if candidate == folder or folder in candidate.parents:
                return '在不外发的目录里'
        if candidate in BLOCKED_FILES:
            return '是凭据文件'
        openclaw = HOME / '.openclaw'
        if openclaw in candidate.parents and not any(part.startswith('workspace') for part in candidate.relative_to(openclaw).parts[:1]):
            return '是 OpenClaw 的配置或凭据'
    return ''


def read_outgoing(path):
    """The bytes of a file an agent asked to send: a non-empty regular file within the size limit."""
    if not os.path.isabs(path):
        raise ValueError('要写绝对路径')
    reason = blocked_path(path)
    if reason:
        raise ValueError(reason)
    try:
        fd = os.open(os.path.realpath(path), os.O_RDONLY | os.O_NOFOLLOW)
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
        return file.read(SEND_FILE_LIMIT + 1)


class Refused(Exception):
    """A user-facing reason an action was not done."""


class Bridge:
    def __init__(self, host, client, user_id, *, home=None, clock=time.time):
        self.host, self.client, self.user = host, client, int(user_id)
        self.home = home or Path.home()
        self.clock = clock
        self.lock = threading.RLock()
        self.state = host.load(STATE, {})
        self.state.setdefault('offset', 0)
        self.state.setdefault('topics', {})
        # message_id -> {'message', 'sending'}: chat messages fetched (the offset is already past them) and not yet
        # handled. A restart mid-transcription lost a voice note without a trace (2026-12-06); start() resumes them.
        self.state.setdefault('inflight', {})
        self.live = {}           # topic -> runtime only: progress and menu messages
        self.queues = {}
        self.buttons = {}        # callback id -> (created, payload)
        self.held = {}           # unbound topic -> messages waiting for the agent choice
        self.creating = set()    # sessions /new has made and not bound yet
        self.adopt_retry = {}    # (name, created) -> when to try making its topic again
        self.status = {'enabled': True, 'failures': 0}
        self.ignored = 0
        self.stopped = threading.Event()

    # ---- state ------------------------------------------------------------------------------------

    def persist(self):
        with self.lock:
            if not self.stopped.is_set():  # a stopped bridge's leftover threads must not overwrite anything
                self.host.save(STATE, self.state)

    def topic(self, thread):
        return self.state['topics'].get(str(thread))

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
                if attempt == 1 and (exc.retry_after or exc.kind == 'network'):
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
        print('telegram: ready as @%s, private-chat topics %s' % (
            me.get('username', '?'), 'on' if me.get('has_topics_enabled') else 'OFF (turn on Threaded Mode in @BotFather)'), flush=True)
        self.clear_stale_progress()
        self.resume_inflight()
        try:
            commands = [{'command': c, 'description': d} for c, d in (
                ('new', '新建 Agent 会话'), ('sessions', '正在运行的会话'), ('cancel', '打断（Esc）'),
                ('clear', '开新对话'), ('screen', '看终端最后几行'), ('model', '切模型'), ('effort', '切档位'), ('usage', '看剩余额度'),
                ('close', '关掉这个会话'), ('help', '用法'))]
            self.client.call('setMyCommands', {'commands': commands, 'scope': {'type': 'all_private_chats'}})
        except telegram_api.TelegramError as exc:
            print('telegram: %s (command menu not set)' % exc.summary(), flush=True)
        threading.Thread(target=self.watch, daemon=True, name='telegram-watch').start()
        self.poll()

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
            if batchable(message):
                with self.lock:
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
            else:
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
        # A topic without a live session is used for the session /new or /sessions picks; from a topic that
        # has one, the pick gets a new topic.
        free = None if live else thread
        if name in ('start', 'help') or (thread is None and not name):
            return self.say(thread, HELP_TOPIC if live else HELP_MAIN)
        if name == 'new':
            return self.offer_agents(thread, args, into=free)
        if name == 'sessions':
            return self.list_sessions(thread, into=free)
        if name == 'usage':
            return self.show_usage(thread, bound if live else None)
        if thread is None:
            return self.notice(None, '这里只有 /new、/sessions、/help；跟 Agent 说话请到它的话题里。')
        if not live:
            return self.notice(thread, self.ended_text(bound))
        if name == 'screen':
            return self.show_screen(thread, bound)
        if name == 'cancel':
            self.act(thread, bound, lambda session: self.host.send_keys(session['name'], 'Escape', pause=0))
            return self.notice(thread, '已按 Esc。')
        if name == 'clear':
            agent = bound['agent']
            self.act(thread, bound, lambda session: self.host.slash(session['name'], self.host.AGENTS[agent]['new'], agent=agent))
            return self.notice(thread, '已开新对话。')
        if name in ('model', 'effort'):
            return self.offer_options(thread, bound, name)
        if name == 'close':
            return self.say(thread, '关掉这个 tmux 会话？Agent 会退出，对话记录留在本机；这个话题也会删掉。',
                            buttons=[[self.button('确认关闭', kind='close', topic=thread, session=bound['session']),
                                      self.button('算了', kind='dismiss')]])
        return self.notice(thread, '没有这个命令。/help 看用法；普通文字直接发就行。')

    def offer_agents(self, thread, nickname='', *, into=None):
        """Asks in `thread`; the new session goes into topic `into`, or a new topic when that is None."""
        rows = [[self.button(self.host.AGENTS[agent]['label'], kind='new', agent=agent, nickname=nickname, topic=into)
                 for agent in ('claude', 'codex')],
                [self.button(self.host.AGENTS[agent]['label'], kind='new', agent=agent, nickname=nickname, topic=into)
                 for agent in ('codebuddy', 'pi')]]
        if into is None:
            text = '选一个 Agent：' if thread is None else '选一个 Agent，会新建一个话题：'
        else:
            text = '这个话题还没有会话。选一个 Agent' + ('，刚才的消息会在建好后发过去' if into in self.held else '') + '：'
        return self.say(thread, text, buttons=rows)

    def list_sessions(self, thread=None, *, into=None):
        sessions = [s for s in self.host.list_sessions() if s['agent'] and s['state'] != 'exited' and not s['dead']]
        if not sessions:
            return self.say(thread, '没有正在运行的 Agent 会话。发 /new 新建。')
        bound = {(t['session'], t['created']): t for t in self.state['topics'].values() if not t.get('closed')}
        lines, rows = [], []
        for session in sessions[:20]:
            title = '%s · %s' % (session['agent_label'], session['nickname'])
            if (session['name'], session['created']) in bound:
                lines.append('• %s（已在话题「%s」）' % (telegram_format.escape(title), telegram_format.escape(bound[(session['name'], session['created'])]['title'])))
            else:
                lines.append('• ' + telegram_format.escape(title))
                rows.append([self.button(('在这个话题打开：' if into else '在 TG 打开：') + title[:40], kind='bind',
                                         session=session['name'], created=session['created'], topic=into)])
        return self.say(thread, '正在运行的会话：\n' + '\n'.join(lines), buttons=rows or None)

    def show_screen(self, thread, bound):
        session = self.current(bound)
        text = self.host.clean(self.host.screen(session['name']))
        tail = '\n'.join(text.split('\n')[-SCREEN_LINES:]) or '（屏幕是空的）'
        markup, _ = telegram_format.code_blocks(tail.split('\n'), '')[-1]
        return self.say(thread, markup)

    def show_usage(self, thread, bound):
        """Remaining subscription quota as the page's 额度 sheet shows it: for the topic's agent (Pi on the
        Codex provider uses Codex's), or Claude and Codex outside a session."""
        agents = ['claude', 'codex']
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
        self.edit(message_id, '\n\n'.join(self.usage_text(agent) for agent in agents))

    def usage_text(self, agent):
        title = 'Codex' if agent == 'codex' else 'Claude'
        reader = model_catalogs.codex_usage if agent == 'codex' else model_catalogs.claude_usage
        try:
            data = reader(self.host.AGENTS[agent]['command'], Path.home())
        except RuntimeError as exc:  # the readers' messages are written for users
            return '<b>%s 额度</b>：没读到（%s）' % (title, telegram_format.escape(str(exc)[:200]))
        account = data.get('account_label')
        lines = ['<b>%s 账号额度</b>%s' % (title, '（%s）' % telegram_format.escape(account) if account else '')]
        now = self.clock()
        for window in data['windows']:
            minutes = window['minutes']
            span = ('%d 天' % (minutes // 1440) if minutes % 1440 == 0 else
                    '%d 小时' % (minutes // 60) if minutes % 60 == 0 else '%d 分钟' % minutes)
            left = ('%.1f' % min(100, max(0, 100 - window['used']))).rstrip('0').rstrip('.')
            lines.append('• %s额度：剩余 <b>%s%%</b> · %s' % (span, left, reset_text(window.get('reset_at'), now)))
        if not data['windows']:
            lines.append('暂无订阅额度数据。')
        if agent == 'codex':
            lines.append('剩余重置 %d 次' % data['reset_count'] if data.get('reset_count') is not None else '重置次数未返回')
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
        with self.lock:
            entry = self.buttons.get(callback.get('data'))
            if entry and entry[1]['kind'] not in ('key', 'screen'):  # these can be pressed again (↓ ↓ ↓); the rest act once
                del self.buttons[callback['data']]
        message_id = (callback.get('message') or {}).get('message_id')
        if entry is None:
            self.answer(callback, '按钮已过期，请重新发命令。')
            return
        payload = entry[1]
        kind = payload['kind']
        try:
            if kind == 'dismiss':
                self.answer(callback)
                self.delete(message_id)
            elif kind == 'new':
                self.answer(callback, '正在新建…')
                self.new_session(payload['agent'], payload.get('nickname', ''), payload.get('topic'), message_id)
            elif kind == 'bind':
                self.answer(callback)
                self.bind_existing(payload['session'], payload['created'], message_id, payload.get('topic'))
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

    def new_session(self, agent, nickname, thread, message_id):
        try:
            name = self.host.create_session(agent, nickname)
        except (RuntimeError, ValueError) as exc:
            raise Refused('没建成：%s' % exc) from None
        with self.lock:
            self.creating.add(name)
        try:
            self.set_up_session(agent, name, thread, message_id)
        finally:
            with self.lock:
                self.creating.discard(name)

    def set_up_session(self, agent, name, thread, message_id):
        session = self.wait_for_session(name)
        title = '%s · %s' % (self.host.AGENTS[agent]['label'], session['nickname'] if session else name)
        if thread is None:
            thread = self.create_topic(title)
            if message_id:
                self.edit(message_id, '已新建 %s，到话题「%s」里说话。' % (telegram_format.escape(name), telegram_format.escape(title)))
        else:
            if message_id:
                self.delete(message_id)
            self.rename_topic(thread, title)
        self.bind(thread, name, session['created'] if session else 0, agent, title)
        self.say(thread, '已连接 %s 会话 <code>%s</code>，直接在这里说话。\n%s' % (
            self.host.AGENTS[agent]['label'], telegram_format.escape(name), HELP_TOPIC))
        held = self.held.pop(thread, None)
        if held:
            if not self.wait_for_agent(name, session['created']):
                self.notice(thread, '%s 没在 45 秒内启动好，刚才的消息没发；请用 /screen 看看。' % self.host.AGENTS[agent]['label'])
                return
            self.handle_batch(thread, held)

    def wait_for_session(self, name):
        """create_session returns once tmux has the session; its creation time is what the binding checks."""
        for _ in range(20):
            try:
                return self.host.find_session(name)
            except KeyError:
                time.sleep(0.2)
        raise Refused('会话建好后又不见了（Agent 可能启动失败），请在网页或终端里看看。')

    def bind_existing(self, name, created, message_id, thread=None):
        try:
            session = self.host.find_session(name)
        except KeyError:
            raise Refused('这个会话已经不在了。') from None
        if session['created'] != created or not session['agent']:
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
                 'last_reply': None, 'hinted': False}
        with self.lock:
            self.state['topics'][str(thread)] = topic
        seen = self.observe(topic)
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
            if payload['option'] == 'model':
                self.host.set_model(session, payload['value'])
            else:
                self.host.set_effort(session, payload['value'])
        display = payload['display'] if payload['option'] == 'effort' else payload['value']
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
            self.host.close_session(session['name'])
        self.end(thread, '已关闭', announce=False)
        if not self.drop_topic(thread):
            self.edit(message_id, '已关闭会话 <code>%s</code>；话题没删掉，可以手动删。' % telegram_format.escape(session['name']))
            self.rename_topic(thread, '✖ ' + bound['title'])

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

    def current(self, bound):
        """The bound session as it is now; Refused (and the topic ended) when it is gone or replaced."""
        try:
            session = self.host.find_session(bound['session'])
        except KeyError:
            session = None
        if not session or session['created'] != bound['created']:
            self.end(self.thread_for(bound), 'tmux 会话已关闭')
            raise Refused(self.ended_text(bound))
        if not session['agent'] or session['dead'] or session['state'] == 'exited' or session['agent'] != bound['agent']:
            if self.starting(session):
                raise Refused('Agent 还在启动，过几秒再发。')
            self.end(self.thread_for(bound), '%s 已退出' % self.host.AGENTS[bound['agent']]['label'])
            raise Refused(self.ended_text(bound))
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
                return True
            time.sleep(0.5)
        return False

    def act(self, thread, bound, action):
        session = self.current(bound)
        with self.session_lock(session['name']):
            action(session)

    def handle_batch(self, thread, messages):
        bound = self.topic(thread) if thread else None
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
        messages = sorted(messages, key=lambda m: m['message_id'])
        words, lines, attachments = [], [], []
        for message in messages:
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
        if not bound.get('hinted'):
            text = HINT + '\n' + text
        try:
            session = self.current(bound)
        except Refused as exc:
            return self.notice(thread, str(exc))
        body = {'text': text, 'id': 'tg:%d' % messages[0]['message_id'],
                'voice_session': {'agent': bound['agent'], 'created': bound['created']}}
        with self.session_lock(session['name']):
            self.sending(messages)
            status, result = self.host.deliver_message(session['name'], body)
        if status == 200:
            with self.lock:
                bound['hinted'] = True
            self.persist()
            self.react(messages[-1]['message_id'])
            return None
        if result.get('code') == 'VOICE_CHOICE_OPEN':
            return self.notice(thread, '没发出：Agent 正停在选择菜单上，先点菜单里的按钮，再重发。')
        if result.get('code') == 'VOICE_SESSION_CHANGED':
            self.end(thread, '会话已变化')
            return self.notice(thread, self.ended_text(bound))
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
        quote = quoted(message, thread)
        if quote:
            words.append(quote)
        if message.get('text') or message.get('caption'):
            words.append(message.get('text') or message.get('caption'))
        lines = []
        if message.get('voice'):
            data = self.download(message['voice'])
            text = self.transcribe(data)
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
        return '这个话题的会话已结束%s。在这里发 /new 可以新建一个接上。' % ('（%s）' % reason if reason else '') if bound else \
            '这个话题没有连着会话。在这里发 /new 新建一个接上。'

    def end(self, thread, reason, announce=True):
        """Unbinds the topic; True when this call did it."""
        if thread is None:
            return False
        with self.lock:
            bound = self.topic(thread)
            if not bound or bound.get('closed'):
                return False
            bound['closed'] = True
            bound['ended'] = reason or '话题已删除'
            live = self.live.pop(str(thread), {})
        self.persist()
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
        if not session or session['created'] != bound['created']:
            return None
        if not session['agent'] or session['dead'] or session['state'] == 'exited' or session['agent'] != bound['agent']:
            return {'session': session, 'starting': True} if self.starting(session) else {'session': session, 'exited': True}
        raw = self.host.screen(session['name'])
        if bound['agent'] == 'pi':
            self.host.update_pi_turn(session, full=True)
            reply, working = session.get('reply'), self.host.busy(raw, 'pi')
        else:
            reply, working = reply_status.native_status(bound['agent'], session.pop('_agent_process', None), self.home, full=True)
            if working is None:
                working = self.host.busy(raw, bound['agent'])
        return {'session': session, 'raw': raw, 'working': bool(working), 'reply': reply}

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
        for session in self.host.list_sessions():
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
        seen = self.observe(bound)
        if seen is None:
            # Closed on the page or in a terminal: the topic goes, as with /close. An agent that exited
            # with its tmux session still there keeps the topic and says so (below).
            if self.end(thread, 'tmux 会话已关闭', announce=False) and not self.drop_topic(thread):
                self.notice(thread, '会话已结束：tmux 会话已关闭。在这里发 /new 可以新建一个接上。')
            return None
        if seen.get('unknown'):
            return None
        if seen.get('exited'):
            return self.end(thread, '%s 已退出' % self.host.AGENTS[bound['agent']]['label'])
        if seen.get('starting'):
            return None
        live = self.live.setdefault(str(thread), {})
        now = time.monotonic()
        reply = seen['reply'] or {}
        fresh = reply.get('id') and reply.get('id') != bound.get('last_reply') and reply.get('text')
        if fresh and not (bound['agent'] == 'pi' and seen['working']) and now >= live.get('retry_at', 0):
            if reply.get('at') and self.now_ms() - reply['at'] > REPLY_MAX_AGE:
                bound['last_reply'] = reply['id']
                self.persist()
            else:
                try:
                    self.push_reply(thread, reply['text'])
                except telegram_api.TelegramError:
                    live['retries'] = live.get('retries', 0) + 1
                    live['retry_at'] = now + min(2 ** live['retries'], 60)
                    return None
                live.pop('retries', None)
                bound['last_reply'] = reply['id']
                self.persist()
                badges = getattr(self.host, 'badges', None)
                if badges and reply.get('scope') and reply.get('at'):
                    badges.read_everywhere(push_badge.session_key(seen['session']), [reply['scope'], reply['id'], reply['at']])
                if live.get('progress'):
                    self.delete(live.pop('progress'))
                    self.forget_progress(bound)
        if seen['working']:
            live.pop('idle_since', None)
            if not live.get('progress'):
                live['progress_buttons'] = [[self.button('看屏幕', kind='screen', session=bound['session'])]]
                live['progress'] = self.say(thread, '⏳ 运行中', buttons=live['progress_buttons'])
                live['started'] = live['edited'] = now
                with self.lock:
                    bound['progress'] = live['progress']  # deleted after a restart, see clear_stale_progress
                self.persist()
            elif now - live['edited'] >= PROGRESS_EVERY:
                live['edited'] = now
                self.edit(live['progress'], '⏳ 运行中 · %s' % elapsed(now - live['started']), live.get('progress_buttons'))
        elif live.get('progress'):
            live.setdefault('idle_since', now)
            if now - live['idle_since'] >= NO_REPLY_GRACE:
                self.edit(live.pop('progress'), '⏹ 这一轮结束了，没有新的答复（可能被打断）。')
                live.pop('idle_since', None)
                self.forget_progress(bound)
        self.update_menu(thread, bound, seen['raw'], live)
        return None

    def update_menu(self, thread, bound, raw, live):
        text = self.host.clean(raw)
        showing = (menu_showing(text) and not self.host.input_box_open(raw, bound['agent'])
                   and not any(prompt in text for prompt in self.host.TRUST_PROMPTS))
        if showing:
            tail = '\n'.join(text.split('\n')[-MENU_LINES:])
            key = hashlib.sha1(tail.encode()).hexdigest()
            if key == live.get('menu_key'):
                return
            # CodeBuddy's menus ignore digit keys (2026-12-06, v2.187): arrows and Enter only.
            rows = MENU_KEYS[1:] if bound['agent'] == 'codebuddy' else MENU_KEYS
            how = '用 ↑↓ 移到选项，再按回车' if bound['agent'] == 'codebuddy' else '点按钮就是在终端里按那个键'
            markup = '<b>Agent 在等你选</b>\n%s\n%s：' % (telegram_format.code_blocks(tail.split('\n'), '')[-1][0], how)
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
            raw = self.host.screen(bound['session'])
        except RuntimeError:
            return
        self.update_menu(thread, bound, raw, live)

    def push_reply(self, thread, text):
        body, files = telegram_format.extract_send_files(text)
        messages = telegram_format.chunks(body) if body else []
        for markup, plain in messages[:REPLY_MESSAGES]:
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

    def send_file(self, thread, path, caption):
        name = os.path.basename(path) or 'file'
        try:
            data = read_outgoing(path)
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
    seconds = int(seconds)
    if seconds < 60:
        return '%d 秒' % seconds
    if seconds < 3600:
        return '%d 分 %d 秒' % divmod(seconds, 60)
    return '%d 小时 %d 分' % (seconds // 3600, seconds % 3600 // 60)


def start(host):
    """Called by the server at startup: runs the bridge in a thread when a token and a user are configured."""
    try:
        config = host.load(CONFIG, None)
    except ValueError:
        config = {}
    if config is None:
        return None
    try:
        user = int(config['allowed_user_id'])
        proxy = telegram_api.parse_proxy(config.get('proxy'))
    except (KeyError, TypeError, ValueError):
        print('telegram: %s is invalid; Telegram stays off' % CONFIG, flush=True)
        return None
    token = load_token()
    if not token:
        print('telegram: no bot token in the keychain (service %s); Telegram stays off' % KEYCHAIN_SERVICE, flush=True)
        host.save(STATUS, {'enabled': False, 'reason': 'no token'})
        return None
    bridge = Bridge(host, telegram_api.Client(token, proxy), user)
    bridge.mark(enabled=True, started_at=bridge.now_ms())
    threading.Thread(target=bridge.start, daemon=True, name='telegram-poll').start()
    return bridge
