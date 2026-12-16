#!/usr/bin/env python3
"""Agent Chat: a phone-sized web front for the agent CLIs living in this Mac's tmux sessions.

Standard library only. Listens on 127.0.0.1 with Tailscale Serve's tailnet-only HTTPS in front, or, with
AGENT_CHAT_TAILNET=1, also answers plain HTTP on this Mac's Tailscale address (WireGuard carries it).
The web and a terminal (Termius) drive the same tmux session: output is read with capture-pane,
input goes in with paste-buffer / send-keys. Text sent to a session at a shell prompt is run by that
shell, so the page is a remote terminal for whoever holds the password. Model pickers query the
configured agent CLI's model catalog.
"""
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import threading
import time
import unicodedata
from functools import lru_cache
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

import agy_login
import agy_native
import agy_session
import model_catalogs
import private_pi
import private_accounts
import private_inbox
import skill_card
import private_actions
import private_profiles
import push_badge
import reply_status
import recovery
import native_commands
import telegram_bridge
import voice_transcription

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('AGENT_CHAT_HOME', Path.home() / '.agent-chat'))
HOST = '127.0.0.1'
# Direct access by Tailscale IP, for a tailnet without HTTPS certificates. The socket then has to listen on
# every interface (the Tailscale address may not exist yet at boot), so each request is filtered instead:
# see direct_allowed.
TAILNET = os.environ.get('AGENT_CHAT_TAILNET') == '1'
TAILSCALE_RANGE = ipaddress.ip_network('100.64.0.0/10')
PORT = int(os.environ.get('AGENT_CHAT_PORT', '18795'))
TMUX = os.environ.get('AGENT_CHAT_TMUX') or shutil.which('tmux') or '/opt/homebrew/bin/tmux'
COOKIE = 'agent_chat'
MIN_PASSWORD = 8
REMEMBER_SECONDS = 30 * 86400
SESSION_SECONDS = 12 * 3600
HISTORY_LINES = 3000
# Routing only: changing this switch must never change a running pane's capabilities.
AGY_WORK = os.environ.get('AGENT_CHAT_AGY_NATIVE', '1') == '1'
# Pictures and other files sent from the page are kept here and the message carries their path; the agent opens
# the file with its own tools. Day folders older than UPLOAD_DAYS are deleted when the next upload comes in
# (pictures 2026-11-27, any file 2026-12-01).
UPLOADS = DATA / 'uploads'
UPLOAD_LIMIT = 20 * 1024 * 1024
UPLOAD_DAYS = 30

# Default commands; zsh -ic gives them the login PATH and proxy env. A machine whose CLI needs another
# launch line (a node version manager, other flags) overrides 'command' per agent in DATA/agents.json.
SHELL_ONLY = 'shell'  # "new session" choice that starts no agent
# Agent TUIs run inline so tmux keeps scrollback for the page.
# Codex's update check is off for these sessions: its "Update available" prompt opens with "Update now"
# selected, so the first chat message's Enter ran a self-update and Codex exited, closing the tmux
# session (2026-11-14, when 0.169.0 came out). Updating stays a deliberate step in a terminal.
AGENTS = {
    'claude': {'label': 'Claude', 'command': 'CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1 claude --permission-mode bypassPermissions', 'new': '/clear'},
    'codex': {'label': 'Codex', 'command': 'codex -c check_for_update_on_startup=false --no-alt-screen --sandbox danger-full-access --ask-for-approval never', 'new': '/new'},
    'codebuddy': {'label': 'CodeBuddy', 'command': 'codebuddy -y', 'new': '/clear'},
    'pi': {'label': 'Pi', 'command': 'pi --tui-mode regular', 'new': '/new'},
    'agy': {'label': 'Antigravity', 'command': 'agy', 'new': '/new'},
}
# Every agent starts this wide. A desktop window shows the CLI's lines whole and a phone wraps each long line
# (2026-11-23; this replaced a wide/narrow toggle, because each resize left Claude's latest output twice in the
# scrollback). Pi needs about this much: it cuts its footer from the right once usage counters are added, and at
# 46 columns the model and thinking level fell off it.
PANE_WIDTH = 100
for _agent, _override in json.loads((DATA / 'agents.json').read_text()).items() if (DATA / 'agents.json').exists() else ():
    AGENTS[_agent]['command'] = _override['command']
    if _agent == 'pi' and 'private_command' in _override:
        AGENTS['pi']['private_command'] = _override['private_command']
SHELLS = {'zsh', 'bash', 'sh', 'fish', 'login', '-zsh', '-bash'}
KEYS = {'Up', 'Down', 'Left', 'Right', 'S-Left', 'Enter', 'Escape', 'Tab', 'BTab', 'C-c', 'BSpace', 'Space',
        '1', '2', '3', '4', '5', '6', '7', '8', '9', 'y', 'n', 's'}
NAME_RE = re.compile(r'^[A-Za-z0-9_.@%+=-]{1,80}$')
BOX_ONLY = re.compile(r'^[\s─━│┃╭╮╰╯┌┐└┘├┤┬┴┼═║▔▁▏▕╌╍]+$')
PADDED_BLANK = '  '  # static/app.js blocks() matches this exact string
CURSOR = re.compile(r'^\s*(?:[│|]\s*)?[❯›>]\s*(?:\d+\.\s+)?(\S.*)$')

state_lock = threading.Lock()
session_locks = {}
seen_messages = {}
# Recordings a /voice request is receiving, transcribing or sending, by (session, message id). When the page loses
# the reply on a bad network it asks about its message before uploading the recording again (2026-12-01).
voice_working = {}
login_failures = {'count': 0, 'until': 0.0}
voice_lock = threading.Lock()
badges = None
google_login = agy_login.Login()
bridge = None


def load(name, default):
    try:
        return json.loads((DATA / name).read_text())
    except FileNotFoundError:
        return default


def save(name, value):
    (DATA / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = DATA / (name + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(DATA / name)


def models():
    return json.loads((ROOT / 'models.json').read_text())


def image_type(data):
    """The formats every agent's file reader takes as a picture, told by their first bytes."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    return None


def file_name(name):
    """The sender's own file name, so the agent sees what the file is (报告.pdf, data.csv). Only letters, digits
    and . _ - are kept: the name cannot leave the day folder or break the message line."""
    name = re.sub(r'[^\w.-]+', '_', unicodedata.normalize('NFC', name)).strip('._')
    stem, dot, ext = name.rpartition('.')
    if not dot:
        stem, ext = name, ''
    return (stem[:60].rstrip('._') or 'file') + dot + ext[:10]


def save_upload(data, kind, name=''):
    """kind is the picture format from image_type, or None for any other file, which keeps its own name."""
    cutoff = time.strftime('%Y%m%d', time.localtime(time.time() - UPLOAD_DAYS * 86400))
    UPLOADS.mkdir(mode=0o700, parents=True, exist_ok=True)
    for folder in UPLOADS.iterdir():
        if folder.is_dir() and re.fullmatch(r'\d{8}', folder.name) and folder.name < cutoff:
            shutil.rmtree(folder)
    folder = UPLOADS / time.strftime('%Y%m%d')
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = '%s-%s' % (time.strftime('%H%M%S'), secrets.token_hex(3))
    path = folder / ('%s.%s' % (stamp, kind) if kind else '%s-%s' % (stamp, file_name(name)))
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
        file.write(data)
    return str(path)


# ---- password and login -------------------------------------------------------------------------

def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=32)
    return {'salt': salt.hex(), 'hash': digest.hex()}


def check_password(password):
    stored = load('auth.json', {}).get('password')
    if not stored:
        return False
    return hmac.compare_digest(hash_password(password, bytes.fromhex(stored['salt']))['hash'], stored['hash'])


def first_password(password):
    """First run: the page sets the password. Checked and written under one lock, and only while none is
    stored, so this can never replace an existing password; changing one stays a terminal step."""
    with state_lock:
        if load('auth.json', {}).get('password'):
            return False
        save('auth.json', {'password': hash_password(password), 'logins': {}})
    return True


def new_login(remember):
    token = secrets.token_urlsafe(32)
    with state_lock:
        auth = load('auth.json', {})
        now = time.time()
        logins = {k: v for k, v in auth.get('logins', {}).items() if v > now}
        logins[hashlib.sha256(token.encode()).hexdigest()] = now + (REMEMBER_SECONDS if remember else SESSION_SECONDS)
        auth['logins'] = logins
        save('auth.json', auth)
    return token


def login_valid(token):
    if not token:
        return False
    return load('auth.json', {}).get('logins', {}).get(hashlib.sha256(token.encode()).hexdigest(), 0) > time.time()


def drop_login(token):
    with state_lock:
        auth = load('auth.json', {})
        auth.get('logins', {}).pop(hashlib.sha256((token or '').encode()).hexdigest(), None)
        save('auth.json', auth)


def direct_allowed(peer, local, host):
    """A request that did not come through loopback is served only if it is tailnet traffic: sent from a
    Tailscale address, to this Mac's Tailscale address, and asked for by that IP. The first two keep the
    LAN and the internet out although the socket listens everywhere. The Host rule stops DNS rebinding,
    where a web page's own domain is pointed at this address so its scripts count as same-origin -- on a
    fresh install that would let the page set the first password."""
    try:
        tailnet = ipaddress.ip_address(peer) in TAILSCALE_RANGE and ipaddress.ip_address(local) in TAILSCALE_RANGE
    except ValueError:
        return False
    return TAILNET and tailnet and (host or '').rsplit(':', 1)[0] == local


# ---- tmux -----------------------------------------------------------------------------------------

def tmux(*args, data=None, check=True):
    proc = subprocess.run([TMUX, '-u', *args], input=data, capture_output=True, text=True, timeout=15)
    if check and proc.returncode:
        error = proc.stderr.strip()
        if args[0] == 'list-panes' and (error.startswith('no server running on ')
                                        or error.startswith('error connecting to ') and error.endswith('(No such file or directory)')):
            return ''
        raise RuntimeError(error or 'tmux failed')
    return proc.stdout


def target(name):
    return '=' + name + ':'


def session_lock(name):
    with state_lock:
        return session_locks.setdefault(name, threading.Lock())


def list_sessions(only=None):
    """All tmux sessions, or with only= just that one: the chat page polls every second and needs no ps
    run for the other panes."""
    out = tmux('list-panes', '-a', '-F', '#{session_name}\t#{session_created}\t#{session_attached}\t#{pane_current_command}\t#{pane_tty}\t#{window_active}\t#{pane_active}\t#{pane_dead}\t#{history_size}\t#{history_limit}\t#{pid}:#{start_time}:#{session_id}:#{pane_id}:#{pane_pid}\t#{AC_RECOVERY}#{?AC_PRIVATE,|#{AC_PRIVATE},}')
    rows = {}
    for line in out.splitlines():
        name, created, attached, command, tty, window_active, pane_active, dead, history_size, history_limit, identity, candidate = line.split('\t')
        if only is not None and name != only:
            continue
        if name in rows and not (window_active == '1' and pane_active == '1'):
            continue
        candidate, _, private = candidate.partition('|')
        rows[name] = {'name': name, 'private': private, 'created': int(created), 'attached': int(attached), 'command': command,
                      'pane': hashlib.sha256(identity.encode()).hexdigest()[:24], 'candidate': candidate, 'tty': tty, 'dead': dead == '1',
                      'history_complete': int(history_size) <= HISTORY_LINES and int(history_size) < int(history_limit)}
    meta = load('sessions.json', {})
    result = []
    for row in rows.values():
        saved = meta.get(row['name'], {})
        agent = detect_agent(row) or saved.get('agent')
        shell = row['command'] in SHELLS or row['dead']
        process = row.get('_agent_process')
        run = hashlib.sha256(f"{row['pane']}:{process[0] if process else ''}".encode()).hexdigest()[:24]
        private = row['private']
        if private or row.get('private_host') or saved.get('private_run'):
            # A marked, orphaned or partially created pane must never become a work agent.
            if (not private or not row.get('private_host') or agent != 'pi' or not process or shell
                    or saved.get('private_run') != private or saved.get('private_pane') != row['pane']
                    or saved.get('private_pid') != process[0] or saved.get('dialog') != row['private_host']):
                continue
        result.append({'name': row['name'], 'pane': row['pane'], 'run': run, 'candidate': row['candidate'],
                       'nickname': saved.get('nickname') or row['name'], 'agent': None if shell else agent,
                       'agent_label': AGENTS[agent]['label'] if agent and not shell else ('Shell' if shell else '未知'),
                       'created': row['created'], 'attached': row['attached'], 'model': saved.get('model'), 'effort': saved.get('effort'),
                       'account': saved.get('account'),
                       'state': 'exited' if shell else 'unknown', 'dead': row['dead'], 'history_complete': row['history_complete'],
                       '_agent_process': row.get('_agent_process')})
        if private:
            result[-1].update(private=True, dialog=saved['dialog'], native_pi=bool(saved.get('native_pi')),
                              agent_label='AgentsBot' if saved.get('native_pi') else 'AgentsBot · 旧版沙箱',
                              project=str(private_pi.folder(Path.home(), saved['dialog']) / 'project'))
        if not process and not shell and (row.get('unmanaged_agy') or row['command'] == 'agy'):
            result[-1].update(read_only=True, agent=None, agent_label='Antigravity · 未接管')
        elif agent == 'agy' and not shell:
            if row.get('agy_native'):
                result[-1].update(agy_native=True, project=saved.get('project'))
            else:
                result[-1]['agent_label'] += ' · 原版·仅聊天'
    return sorted(result, key=lambda r: -r['created'])


def detect_agent(row):
    """What runs in the pane's foreground, from the processes on its tty."""
    try:
        ps = subprocess.run(['ps', '-o', 'pid=,etime=,stat=,command=', '-t', row['tty'].replace('/dev/', '')],
                            capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in ps.splitlines():
        fields = line.split(None, 3)
        if len(fields) != 4 or not fields[0].isdigit():
            continue
        pid, elapsed, status, command = fields
        # '+' marks the terminal's foreground process group. Background helpers can also be named codex.
        if '+' not in status:
            continue
        words = command.split()
        executable = Path(words[0]).name
        if executable == 'node' and len(words) > 1:
            executable = Path(words[1]).name
        if executable.lower().startswith('python') and f' {ROOT / "private_pi.py"} ' in command:
            row['private_host'] = Path(command.split(f' {ROOT / "private_pi.py"} ', 1)[1].split()[0]).name
            agent = 'pi'
        elif executable == 'account_terminal.mjs' and f' {ROOT / "account_terminal.mjs"} ' in command:
            agent = 'pi'
        elif executable.lower().startswith('python') and f' {ROOT / "agy_native.py"} ' in command:
            if f' {ROOT / "agy_native.py"} {DATA.resolve() / "agy"} ' not in command:
                continue
            row['agy_native'] = True
            agent = 'agy'
        elif executable.lower().startswith('python') and f' {ROOT / "agy_session.py"} ' in command:
            agent = 'agy'
        elif executable == 'agy':
            row['unmanaged_agy'] = True
            continue  # Only the platform supervisor can attest a managed native TUI.
        else:
            agent = 'claude' if executable == 'claude.exe' else executable
        if agent not in AGENTS:
            continue
        days, sep, clock = elapsed.partition('-')
        seconds = int(days) * 86400 if sep else 0
        for i, part in enumerate(reversed((clock if sep else days).split(':'))):
            seconds += int(part) * 60 ** i
        # ps elapsed time has one-second precision.
        row['_agent_process'] = int(pid), int(time.time()) - seconds - 2
        return agent
    return None


def find_session(name):
    if not NAME_RE.match(name or ''):
        raise KeyError(name)
    for row in list_sessions(name):
        if row['name'] == name:
            return row
    raise KeyError(name)


def capture(name, lines=HISTORY_LINES):
    return tmux('capture-pane', '-p', '-J', '-S', '-' + str(lines), '-t', target(name))


def screen(name):
    """Only what is on the pane now: menus are read from here, never from the scrollback."""
    return tmux('capture-pane', '-p', '-J', '-t', target(name))


def clean(text):
    lines = []
    for line in text.replace(' ', ' ').splitlines():
        # Claude pads every line of the user's message to the pane width, its blank lines included, while
        # the gap after the message is a truly empty line. A padded blank is kept as PADDED_BLANK so the
        # page can tell a paragraph break inside a message from the end of it.
        padded = len(line) >= 2 and not line.strip()
        line = line.rstrip()
        if BOX_ONLY.match(line) and line.strip():
            continue
        if line.startswith('│') and line.endswith('│'):
            line = line[1:-1].rstrip()
        if not line and lines and not lines[-1].strip():
            if not padded:
                lines[-1] = ''
            continue
        lines.append(PADDED_BLANK if padded and not line else line)
    while lines and not lines[-1].strip():
        lines.pop()
    return '\n'.join(lines)


PROMPT_LINE = re.compile(r'^\s*[❯›>](\s|$)')
# The cursor row of a confirmation menu ("> 1. Yes") carries the same mark as the input box, but it is a
# question the user has to see and answer, not the composer.
MENU_ROW = re.compile(r'^\s*[❯›>]\s+\d+\.\s')


def drop_composer(text, agent=None):
    """The agent CLIs keep their input box and hint footer at the bottom of the pane; it is not chat.
    The last prompt-marked line is that input box, so it and the few footer lines under it are cut."""
    if agent == 'pi':
        # Pi's editor has no prompt marker (a bare > belongs to its native menu's search field); its rules are
        # gone after clean(), so drop_pi_editor() cuts it from the raw capture.
        return text
    lines = text.split('\n')
    for i in range(len(lines) - 1, max(-1, len(lines) - 8), -1):
        if PROMPT_LINE.match(lines[i]):
            if MENU_ROW.match(lines[i]):
                return text
            return '\n'.join(lines[:i]).rstrip('\n')
    return text


# At the margin: the agents indent their tool output, which may hold a prompt mark of its own.
USER_LINE = re.compile(r'^([❯›>])\s+(\S.*)')
# Continuation of a message: two spaces plus any indent of the user's own. Replies that are indented too start
# with a tree glyph or a dot; Codex shows the user's "- " as "•". Claude's folded tool summary ("  Read 2 files
# (ctrl+o to expand)") sits right under the message at the same indent, and follows every picture sent.
USER_MORE = re.compile(r'^ {2}(?!.*\(ctrl\+o to expand\)\s*$)(\s*[^\s└⎿├│⏺●].*)')
MENU_HINT = re.compile(r'\b(?:enter|esc)\b.*\b(?:select|confirm|cancel|back|exit)\b', re.I)
REPLY_OR_PROMPT = re.compile(r'^\s*[❯›>⏺●•✻✶✳✢✽·∴✔⎿└](\s|$)')


def menu_row(lines, i):
    """A menu's cursor row ("❯ 1. Yes") is followed by the menu's key hint; a message of the user's that starts
    with "1." is followed by the reply or the next prompt instead. Same rule as menuRow() in app.js."""
    if not MENU_ROW.match(lines[i]):
        return False
    for line in lines[i + 1:i + 40]:
        if MENU_HINT.search(line):
            return True
        if REPLY_OR_PROMPT.match(line):
            return False
    return False


def keep_message_gaps(raw, agent):
    """Runs on the raw capture, before clean() turns every blank line into one kind.
    Codex and CodeBuddy show a blank line inside the user's message as an empty line, like the gap after the
    message; the message goes on below it with two-space-indented text, while a reply starts at the margin or
    with a tree glyph. Such a line becomes PADDED_BLANK, what Claude's padded blank lines become, so the page
    keeps the message in one bubble. Codex leaves the input box it drew before its startup redraw in the
    scrollback, with a line of one space under it, never an empty one: that box and its footer are dropped.
    The last input box is the live one; drop_composer() cuts it and the model is read from its footer."""
    lines = raw.split('\n')
    last_prompt = max((i for i, line in enumerate(lines) if PROMPT_LINE.match(line)), default=-1)
    out = []
    in_user = False
    i = 0
    while i < len(lines):
        line = lines[i]
        after = lines[i + 1] if i + 1 < len(lines) else None
        if agent == 'codex' and i < last_prompt and after == ' ' and USER_LINE.match(line):
            i += 2
            while i < len(lines) and lines[i].strip():
                i += 1
            in_user = False
            continue
        if USER_LINE.match(line):
            in_user = True
        elif in_user and line == '' and after is not None and USER_MORE.match(after):
            line = PADDED_BLANK
        elif not (in_user and (USER_MORE.match(line) or (len(line) >= 2 and not line.strip()))):
            in_user = False
        out.append(line)
        i += 1
    return '\n'.join(out)


NEW_CONVERSATION = {agent['new'] for agent in AGENTS.values()}


def last_request(text, limit=120):
    """The user's latest message in a cleaned pane, on one line, for the session list. Slash commands are
    skipped: '/model' says nothing about what the session is working on. The search stops at '/clear' or
    '/new': what was asked before it belongs to a conversation that is over, and showing it makes the
    session look like it still has work open. Same line rules as blocks() in app.js."""
    lines = text.split('\n')
    for i in range(len(lines) - 1, -1, -1):
        match = USER_LINE.match(lines[i])
        if not match or menu_row(lines, i):
            continue
        if match.group(2).split()[0] in NEW_CONVERSATION:
            return ''
        if match.group(2).startswith('/'):
            continue
        parts = [match.group(2).strip()]
        for line in lines[i + 1:]:
            more = USER_MORE.match(line)
            if more:
                parts.append(more.group(1).strip())
            elif line != PADDED_BLANK:
                break
        out = parts[0]
        for part in parts[1:]:
            # The CLI hard-wraps the message: Chinese continues without a space, English words need one back.
            out += (' ' if out[-1].isascii() and part[0].isascii() else '') + part
        return out[:limit]
    return ''


SPINNER = '·✢✳✶✻✽✷✸✹✺*'
ELAPSED = r'\((?:\d+h )?(?:\d+m )?\d+s'


def composer_busy(lines, agent):
    # Read native status immediately above the current composer, not old tool output or a typed draft.
    borders = [i for i, line in enumerate(lines) if re.fullmatch(r'\s*─{5,}\s*', line)]
    if len(borders) < 2:
        return False
    top, bottom = borders[-2:]
    if not any(PROMPT_LINE.match(line) and not MENU_ROW.match(line) for line in lines[top + 1:bottom]):
        return False
    status = [line for line in lines[:top] if line.strip()]
    if not status:
        return False
    if re.match(r'\s*⎿\s+Running(?:…|\.\.\.)\s+\(\d+[hms]\b', status[-1], re.I):
        return True
    # The status row can carry a hanging block below it: a tip, the /btw hint or a todo list.
    i = len(status) - 1
    while i > 0 and re.match(r' {3,}\S', status[i]):
        i -= 1
    if i > 0 and re.match(r'\s*[⎿└]\s', status[i]):
        i -= 1
    row = status[i].rstrip()
    if agent == 'codebuddy':
        # The CLI renders its turn timer one space in, optionally after a spinner and the clipped verb,
        # with optional phase/tokens and an ellipsis when the pane clips the row. The timer is present
        # across phases, not just while a tool runs.
        return bool(re.fullmatch(f'(?:[{SPINNER}] [^()]+)? {ELAPSED}(?: · .+)?[)…]', row))
    # Claude's spinner row is the verb or the active task with an ellipsis, then the timer (possibly clipped
    # with the interrupt hint); before the timer shows it is a single verb. A finished turn reads
    # "✻ Worked for 26s", which a narrow pane may also clip with an ellipsis.
    return bool(re.fullmatch(f'[{SPINNER}] (?:\\S[^()]*… {ELAPSED}.*|\\S+…)', row))


def busy(text, agent=None):
    lines = text.rstrip().splitlines()
    if agent == 'pi':
        # Pi's spinner is embedded in the editor border, even without an Esc hint.
        borders = [line for line in lines[-32:] if re.match(r'^─{2,}(?:\s*[\u2801-\u28ff]|─*\s*$)', line)]
        if len(borders) >= 2 and re.search(r'[\u2801-\u28ff]', borders[-2]):
            return True
    tail = '\n'.join(lines[-12:]).lower()
    if 'esc to interrupt' in tail or re.search(r'\(\d+s\b[^)]*esc', tail):
        return True
    # Codex clips "• Working (1m 05s • esc to interrupt)" to the pane width; a long header hides the hint.
    if agent == 'codex' and any(re.match(f'• .*{ELAPSED}(?: •.*|…)$', line.rstrip()) for line in lines[-12:]):
        return True
    return agent in ('claude', 'codebuddy') and composer_busy(lines[-24:], agent)


def pi_message_text(message):
    content = message.get('content', [])
    return content if isinstance(content, str) else ' '.join(part['text'] for part in content if part.get('type') == 'text')


@lru_cache(maxsize=16)
def pi_transcript(path, modified_ns, size):
    """Pi journals contain typed messages: neither terminal redraws nor tool output are replies."""
    private = path.is_relative_to(Path.home() / '.agentsbot')
    if private:
        stamp = private_pi.safe_file(path)
        stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding='utf-8')
    else:
        stream = path.open(encoding='utf-8')
    with stream as log:
        if private:
            opened = os.fstat(log.fileno())
            if [opened.st_dev, opened.st_ino, opened.st_ctime_ns] != stamp:
                raise ValueError('私人记录已变化')
        header = json.loads(next(log))
        if private and (not path.name.endswith(str(header.get('id')) + '.jsonl')
                        or header.get('cwd') != str(path.parent.parent / 'project')):
            raise ValueError('私人记录身份不符')
        if header.get('type') != 'session':
            return '', (), None, None, (), None, {}
        entries = {}
        leaf = None
        for line in log:
            if not line.endswith('\n'):
                break  # the Pi process may still be appending this entry
            entry = json.loads(line)
            if entry.get('id'):
                leaf = entry['id']
                entries[leaf] = entry
    links, citing, last_message = {}, None, None
    preview, preview_at, selection, asked, finals = None, None, None, [], []
    while leaf:
        entry = entries.get(leaf, {})
        leaf = entry.get('parentId')
        if selection is None and entry.get('type') == 'model_change':
            selection = (entry.get('provider'), entry.get('modelId'))
        if entry.get('type') != 'message':
            continue
        msg = entry['message']
        if last_message is None:
            last_message = entry['id']
        if private and citing and msg['role'] == 'toolResult' and msg.get('toolName') in ('history_search', 'history_read', 'private_search'):
            details = msg.get('details') or {}
            for link in details.get('historyRefs', []):
                if '#' + link['code'] in finals[-1][2]:
                    links.setdefault(citing, {})[link['ref']] = (details.get('hostPid'), details.get('session'), link)
        if msg['role'] == 'user':
            citing = None
            asked.append(pi_message_text(msg))
            text = ' '.join(asked[-1].split())
            if preview is None and text and not text.startswith('/'):
                preview, preview_at = text[:120], reply_status.millis(entry.get('timestamp'))
        elif msg['role'] == 'assistant' and msg.get('stopReason') == 'stop':
            text = pi_message_text(msg)
            if text.strip():
                # Keep the current turn distinct from a previous stop followed by tools, retry or a new prompt.
                finals.append((entry['id'], entry.get('timestamp'), text, entry['id'] != last_message))
                citing = entry['id']
    return preview or '', tuple(finals), selection, header.get('id'), tuple(asked), preview_at, links


def pi_pane_settings(name, session=None):
    """What the pane's own Pi published through pi-session-status.ts: provider, transcript path, latest request."""
    settings = tmux('display-message', '-p', '-t', target(name),
                    '#{?#{==:#{@agent-chat-pi-busy},busy},#{@agent-chat-pi-activity},}\t'
                    '#{@agent-chat-pi-provider}\t#{@agent-chat-pi-session}\t#{@agent-chat-pi-request}',
                    check=False).removesuffix('\n')
    if settings.count('\t') >= 3:
        activity, _, settings = settings.partition('\t')
        match = re.fullmatch(r'([a-z]+):(\d{1,4}):(\d{1,4}):(\d{1,4}):(\d{13})', activity)
        if match and session is not None:
            reply_status.activity(session, match[1], *map(int, match.groups()[1:]))
    provider, _, rest = settings.partition('\t')
    filename, _, request = rest.partition('\t')
    return provider, filename, request


def pi_user_messages(name):
    """The user's messages in the pane's transcript, and the request it is sending now: on the first turn the
    transcript may not exist until the assistant answers."""
    _, filename, request = pi_pane_settings(name)
    path = Path(filename)
    if path.is_absolute() and path.suffix == '.jsonl':
        try:
            info = path.stat()
            return pi_transcript(path, info.st_mtime_ns, info.st_size)[4], request
        except (OSError, ValueError, StopIteration):
            pass  # not written yet, or being rewritten; the request still marks the newest message
    return (), request


def message_key(text):
    """Pi renders the user's Markdown (bold, code spans, links) and wraps it to the pane: compare the letters
    and digits. A message of punctuation only ("？") is compared without its whitespace."""
    return re.sub(r'[\W_]+', '', text) or re.sub(r'\s+', '', text)


def mark_pi_messages(raw, messages, request=''):
    """Pi draws the user's message as a panel: a line of spaces above and below the text, between empty lines,
    and the text indented one column. Tool cards are drawn the same way, so a panel is the user's only when its
    text is one of the user's messages. It is rewritten the way Codex shows a message ("› ", then lines indented
    two spaces) so the page needs no Pi rule. Runs on the raw capture: clean() merges the panel's edges into
    the empty lines around it, and then an answer that repeats the message would look the same."""
    keys = {message_key(text) for text in messages if text.strip()}
    flat = ' '.join(request.split())
    newest = message_key(flat) if flat else ''

    def padding(line):
        return len(line) >= 2 and not line.strip()

    lines = raw.split('\n')
    out = []
    i = 0
    while i < len(lines):
        if lines[i] == '' and i + 1 < len(lines) and padding(lines[i + 1]):
            end = next((k for k in range(i + 2, len(lines) - 1) if padding(lines[k]) and lines[k + 1] == ''), None)
            body = lines[i + 2:end] if end else []
            if body and body[0].strip() and all(line.startswith(' ') for line in body):
                key = message_key('\n'.join(body))
                # The extension publishes at most 120 characters of the request.
                if key in keys or (newest and (key == newest or (len(flat) >= 120 and key.startswith(newest)))):
                    out += ['', '› ' + body[0][1:]] + [('  ' + line[1:]) if line.strip() else line for line in body[1:]]
                    i = end + 1
                    continue
        out.append(lines[i])
        i += 1
    return '\n'.join(out)


def drop_pi_editor(raw):
    """Pi's editor sits between two rules at the bottom of the pane, the working spinner on the upper rule and the
    directory and usage footer under the lower one; like the other agents' input boxes it is not chat. Only an
    empty editor is cut: a draft, or a selector (/model, /resume) drawn in its place, stays on the page."""
    lines = raw.split('\n')
    bottom = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 12), -1)
                   if re.fullmatch(r'─{8,}', lines[i].strip())), None)
    if bottom is None:
        return raw
    top = next((i for i in range(bottom - 1, max(-1, bottom - 4), -1) if lines[i].startswith('──')), None)
    if top is None or any(line.strip() for line in lines[top + 1:bottom]):
        return raw
    return '\n'.join(lines[:top])


def pi_working(session, raw):
    """A completed turn can leave the editor spinning for minutes during automatic compaction."""
    started = session.get('activity_at')
    if session.pop('_pi_stopped', False):
        finished = session['reply']['at']
        if not started or (finished is not None and started <= finished):
            return False
    return bool(started or busy(raw, 'pi'))


def update_pi_turn(session, full=False):
    # Only use metadata explicitly published by this pane, not another Pi session in the same directory.
    provider, filename, request = pi_pane_settings(session['name'], session)
    if provider:
        session['model_provider'] = provider if re.fullmatch(r'[\w.-]+', provider) and provider != '-' else None
    session['preview'], session['preview_at'] = request, None  # the extension does not publish when it was sent
    path = Path(filename)
    if not path.is_absolute() or path.suffix != '.jsonl':
        return
    try:
        info = path.stat()
        preview, finals, selection, session_id, _, preview_at, links = pi_transcript(path, info.st_mtime_ns, info.st_size)

        def evidence(status, ident):
            if session.get('private') and ident in links:
                status['citations'] = [r for pid, name, r in links[ident].values()
                    if session.get('name') == 'assistant-' + str(name)
                    and hashlib.sha256(f"{session['pane']}:{pid}".encode()).hexdigest()[:24] == session['run']][:5]
            return status
        if preview:
            session['preview'], session['preview_at'] = preview, preview_at
        if session_id:
            scope = f'pi:{path}'
            reply = None
            if finals:
                ident, stamp, text, followed = finals[0]
                session['_pi_stopped'] = not followed
                reply = (ident, stamp, None if followed else reply_status.excerpt(text))
                if full:
                    reply += (None, text)
            session['reply'] = evidence(reply_status.reply_status(scope, reply), finals[0][0] if finals else None)
        # Older instances of the extension only publish the transcript path. The footer may omit
        # the provider, so match the recorded selection against the visible model before using it.
        if not provider and not session.get('model_provider') and selection and selection[1] == session.get('model'):
            session['model_provider'] = selection[0]
        if full and session_id:
            # Only the Telegram watcher consumes this iterator. Never put history into a web session row.
            return ((evidence(reply_status.reply_status(scope, (ident, stamp, None, None, text)), ident), followed)
                    for ident, stamp, text, followed in finals)
    except FileNotFoundError:
        # Pi has a session path before persisting the first turn.
        session['reply'] = reply_status.reply_status(f'pi:{path}')
    except (OSError, ValueError, StopIteration):
        pass  # concurrent rewrite; retry on the next poll


def ask_agy(session, action, **fields):
    process = session.get('_agent_process')
    if not process:
        return {'error': 'Antigravity 会话还没就绪，请稍后再试。'}
    try:
        return agy_session.request(DATA.resolve() / 'agy', process[0], action, **fields)
    except (OSError, ValueError):
        return {'error': 'Antigravity 会话连接不上，请稍后重试或新建会话。'}


def update_agy_turn(session, full=False):
    state = ask_agy(session, 'status', full=full)
    if 'error' in state:
        if session.get('agy_native'):
            session.update(activity=state['error'], state='unknown', agy_unavailable=True)
        return None, False
    if session.get('agy_native'):
        session['agy_review'] = bool(state.get('review'))
        if state.get('review'):
            session['activity'] = '等待你确认'
        elif state.get('warning'):
            session['activity'] = state['warning']
            session['agy_warning'] = True
        if full:
            scope = 'agy:' + state['scope']
            session['_agy_finals'] = [
                (reply_status.reply_status(scope, (r['id'], r['at'], r['excerpt'], None, r['text'])), True)
                for r in reversed(state.get('finals', []))]
    last, asked = state['last'], state['asked']
    session.update(preview=state['preview'], preview_at=asked, state='busy' if state['working'] else 'idle',
                   model=state.get('model'), effort=state.get('effort'))
    if state['working']:
        session['activity_at'] = asked
        if state.get('cancelling'):
            session['activity'] = '正在取消'
        elif state.get('draft'):
            session['draft_answer'] = state['draft']
    elif state.get('pending'):
        session['activity'] = '已定位原历史，等待下一条消息验证续接'
    result = (last['id'], last['at'], None if state['working'] else last['excerpt'], asked) if last else (None, None, None, asked)
    if full and last:
        result += (last['text'],)
    reply = reply_status.reply_status('agy:' + state['scope'], result)
    if last and last['error']:
        reply['error'] = True
    session['reply'] = reply
    return reply, state['working']


def agy_choice_menu(raw):
    return agy_native.choice_open(clean(raw))


def agy_send_key(session, name, key):
    if key not in agy_native.REVIEW_KEYS:
        return {'error': '不支持这个按键。'}
    result = ask_agy(session, 'key', key=key)
    # Compatibility with an already-running pre-update agy_native wrapper: fall back to tmux send-keys
    # only after verifying the pane is actually showing a confirmation/choice prompt.
    if result.get('error') == '不支持的原生操作。':
        state = ask_agy(session, 'status')
        if state.get('review') or agy_choice_menu(screen(name)):
            send_keys(name, key, pause=0)
            return {}
        return {'error': '当前没有待确认的选项，未发送按键。'}
    return result


def agy_display(session, raw):
    if session.get('agy_unavailable'):
        return session['activity']
    # Never mirror a login prompt, OAuth callback, or account banner into a chat.
    if re.search(r'(?i)select login method|signing in|authorization code|accounts\.google\.com', raw):
        return agy_session.LOGIN
    return '\n'.join(l for l in raw.splitlines() if not (
        agy_login.looks_like_code(l.lstrip(' >')) or ' (Antigravity ' in l or l.startswith('Agent Chat · '))).rstrip()


def session_snapshot(session, raw):
    if session.get('read_only'):
        session.pop('_agent_process', None)
        return '此 AGY 窗口不是平台工作会话，请在原终端操作。'
    if session['agent'] == 'agy':
        update_agy_turn(session)
        session.pop('_agent_process', None)
        session['choice'] = bool(session.get('agy_native') and (session.get('agy_review') or agy_choice_menu(raw)))
        if session['choice'] and not session.get('activity'):
            session['activity'] = '等待你确认'
        return agy_display(session, raw) if session.get('agy_native') else raw.rstrip()
    process = session.pop('_agent_process', None)
    if process and session['agent'] in native_commands.COMMANDS:
        session['commands'] = native_commands.COMMANDS[session['agent']]
    text = clean(keep_message_gaps(raw, session['agent']) if session['agent'] not in (None, 'pi') else raw)
    working = None
    if session['agent'] and session['agent'] != 'pi' and session['state'] != 'exited':
        # The CLI's own records decide when it exposes them; the screen is the fallback.
        target = {'activity_target': session} if session['agent'] == 'codex' else {}
        reply, working = reply_status.native_status(session['agent'], process, Path.home(), **target)
        if working and bridge and bridge.recovery.stale_busy(session['run']):
            working = busy(raw, session['agent'])
        if reply is not None:
            session['reply'] = reply
    if session['state'] != 'exited':
        if working is None:
            working = busy(raw, session['agent'])
        session['state'] = 'busy' if working else 'idle'
    session['choice'] = (session['state'] != 'exited' and choice_menu(text)
                         and not input_box_open(raw, session['agent']))
    update_agent_status(session, text)
    if session['agent'] in ('codex', 'pi') and session['model'] == ASTRA_63:
        session['effort_label'] = ASTRA_EFFORT_LABELS.get(session['effort'])
    if session['agent'] == 'pi' and session['state'] != 'exited':
        update_pi_turn(session)
        session['state'] = 'busy' if pi_working(session, raw) else 'idle'
    if session.get('choice'):
        session['activity'] = '等待你选择'
    elif session['state'] == 'busy' and bridge and cancelling(bridge.web_topic(session)):
        session['activity'] = '正在取消'
    elif session['state'] != 'busy':
        session.pop('activity', None)
        session.pop('activity_at', None)
    if historical_reply(session):
        session['reply']['history'] = True
    return text


def cancelling(topic):
    return bool(topic and topic.get('cancelled') and topic['cancelled'] == (topic.get('anchor') or {}).get('turn'))


def historical_reply(session):
    # The tmux key changed, not the answer. Do not re-badge a reply already delivered before recovery.
    reply = session.get('reply')
    return bool(bridge and reply and reply.get('id') and
                (bridge.web_topic(session) or {}).get('restored_reply') == reply['id'])


def completed_replies():
    """The background watcher uses the same completion records as the UI, without capturing scrollback."""
    replies = {}
    rows = list_sessions()
    for session in bridge.recovery.visible(rows) if bridge else rows:
        agent = session['agent']
        if not agent or session['state'] == 'exited':
            continue
        key = push_badge.session_key(session)
        if agent == 'pi':
            update_pi_turn(session)
            if session.get('reply'):
                try:
                    session['state'] = 'busy' if pi_working(session, screen(session['name'])) else 'idle'
                except (RuntimeError, subprocess.SubprocessError):
                    pass  # The pane can change or exit while we are reading it.
        elif agent == 'agy':
            update_agy_turn(session)
        else:
            session['reply'], _ = reply_status.native_status(agent, session['_agent_process'], Path.home())
        replies[key] = None if historical_reply(session) else push_badge.reply_ref(session)
    return replies


RULE_LINE = re.compile(r'^\s*─{20,}\s*$')


def input_box_open(raw, agent):
    """Claude and CodeBuddy draw their input box as a prompt line between two full-width rules, and a pick-one
    list takes its place. While the box is at the bottom of the (uncleaned) pane, a key hint under it is the
    box's own status line -- Claude waiting out a usage limit shows "Continuing automatically at ... · Esc to
    cancel" there (2026-12-06) -- and no menu is open. Codex draws no rules; Pi's editor has no prompt mark."""
    if agent not in ('claude', 'codebuddy'):
        return False
    lines = raw.rstrip().split('\n')[-40:]
    # The box's lower rule has at most a few status lines under it; its upper rule has the prompt line under it.
    bottom = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 7), -1) if RULE_LINE.match(lines[i])), None)
    top = next((i for i in range(bottom - 1, -1, -1) if RULE_LINE.match(lines[i])), None) if bottom else None
    return top is not None and bool(PROMPT_LINE.match(lines[top + 1]))


def choice_menu(text):
    """True while the CLI shows a pick-one list (e.g. a question with numbered options): either its key hint
    is on screen or the cursor sits on a numbered option. Only the bottom of the pane is read. Callers that
    have the raw pane also check input_box_open()."""
    tail = text.rstrip().splitlines()[-20:]
    # CodeBuddy's /model menu ends in "Enter to apply model · ... · Esc to exit"; missed, a Telegram message went
    # into the open menu and its Enter applied the model instead (2026-12-06).
    hint = any(re.search(r'enter to select|esc to cancel|esc to exit|escape/ctrl\+c cancel', line, re.I) for line in tail)
    cursor = any(re.search(r'[❯›]\s*\d+\.\s', line) for line in tail)
    return hint or cursor


def codex_answer_key_notice(view, key):
    lines = [line.strip() for line in view.splitlines() if line.strip()]
    if not lines or not re.fullmatch(r'enter submit\s+⌃\] skip\s+⇧→ main prompt', lines[-1]):
        return ''
    if key != 'Enter':
        return '预设答案按数字即提交。选 Other 时，请在文字输入框填写后点「发送」。'
    if len(lines) >= 2 and re.fullmatch(r'› \d+\. Other', lines[-2]):
        return '选 Other 自填时，请在文字输入框填写答案后点「发送」。'
    return '回车已发送。若答案显示已排队，Codex 会在当前工具执行完后读取。'


def codex_usage_view(text):
    """识别 Codex 当前屏幕的 /usage 菜单或报表，避免把消息发给覆盖对话的界面。"""
    title = re.search(r'(?m)^[ \t]*Usage(?:[ \t]+·[^\n]*)?[ \t]*$', text)
    footer = re.search(
        r'(?m)^[ \t]*(?:(?:enter open|pgup/pgdn scroll)\s*·\s*)?esc back[ \t]*'
        r'(?:\n[ \t]*tab report\b[^\n]*)?\s*\Z', text)
    return bool(title and footer)


def codex_warnings_view(text):
    """Match the open F2 panel, whose footer takes over the chat input."""
    title = re.search(r'(?m)^[ \t]*Warnings · \d+ of \d+(?: ·[^\n]*)?[ \t]*$', text)
    footer = re.search(r'(?m)^[ \t]*k keep & next · esc dismiss & close\s*\Z', text)
    return bool(title and footer)


ASTRA_63 = 'gpt-6.3-astra'
ASTRA_EFFORT_LABELS = {
    'minimal': 'Light', 'low': 'Light', 'medium': 'Medium', 'high': 'High', 'xhigh': 'Extra High',
    'max': 'Max', 'ultra': 'Ultra', 'persistent': 'Persistent',
}
MODEL_FOOTER = re.compile(r'\s*([A-Za-z0-9][A-Za-z0-9_. -]*?)\s+(minimal|low|medium|high|xhigh|max|ultra|persistent)\s+·(?:\s.*)?', re.I)
CLAUDE_MODEL_LABEL = re.compile(r'\b((?:Opus|Sonnet|Fable|Haiku)\s+\d+(?:\.\d+)*)\b', re.I)
PI_FOOTER = re.compile(r'(?:^|\s)(?:\?|\d+(?:\.\d+)?%)/\S+(?: \(auto\))?(?: • xp)? {2,}'
                       r'(?:\(([\w.-]+)\) )?([\w./:-]+)'
                       r'(?: • (?:thinking )?(off|minimal|low|medium|high|xhigh|max|ultra))?(?: → .*)?$')


def welcome_model_status(agent, lines, *, complete_history=True):
    """Claude and existing CodeBuddy processes print a welcome block, then local command results.
    Claude can reprint its startup defaults after a redraw or /clear: its latest session-only
    confirmations take precedence. Only a result following /model or /effort can update them;
    prose in an agent reply is not a model switch."""
    label, effort, command = None, None, None
    confirmed_label, confirmed_effort = None, None
    for i, line in enumerate(lines):
        if agent == 'claude' and re.match(r'^[^A-Za-z0-9]*Claude Code v\d', line):
            label, effort, command = None, None, None
            # With a partial capture, a preceding session switch may have scrolled out. The welcome
            # defaults cannot then establish the current value, even if a redraw kept them visible.
            header = ' '.join(lines[i:i + 4]) if complete_history else ''
            model = CLAUDE_MODEL_LABEL.search(header)
            level = re.search(r'\bwith (low|medium|high|xhigh|max) effort\b', header, re.I)
            if model:
                label, effort = model.group(1), level.group(1).lower() if level else None
        elif agent == 'codebuddy' and re.match(r'^╭[─ ]*CodeBuddy Code\b', line):
            label, effort, command = None, None, None
            cells = []
            for row in lines[i + 1:i + 22]:
                if PROMPT_LINE.match(row):
                    break
                cells.append(row.split('│', 1)[0].strip())
            for model, level in zip(cells, cells[1:]):
                if re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]*', model) and level in ('minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
                    label, effort = model, level
        prompt = USER_LINE.match(line)
        if prompt:
            command = prompt.group(2).split()[0]
        if command == '/model':
            if agent == 'claude':
                result = re.match(r'^\s*⎿\s+Set model to (.+)$', line)
                model = CLAUDE_MODEL_LABEL.search(result.group(1)) if result else None
                if model:
                    label, command = model.group(1), None
                    confirmed_label = label
            else:
                result = re.match(r'^\s*└\s+Switched (?:this session|model) to (.+?)\.(?:\s.*)?$', line)
                if result:
                    label, command = result.group(1), None
        elif command == '/effort':
            pattern = (r'^\s*⎿\s+Set effort level to (low|medium|high|xhigh|max)\b' if agent == 'claude'
                       else r'^\s*└\s+Model reasoning effort set to (minimal|low|medium|high|xhigh|max)\.')
            result = re.match(pattern, line)
            if result:
                effort, command = result.group(1), None
                if agent == 'claude':
                    confirmed_effort = effort
    return confirmed_label or label, confirmed_effort or effort


def update_agent_status(session, text):
    """Reuse the polling capture to read the CLI's status, without typing or trusting Web-saved values."""
    agent = session.get('agent')
    if agent not in AGENTS:
        return
    session.update(model=None, effort=None)
    if session['state'] == 'exited':
        return
    lines = text.rstrip().splitlines()
    if agent == 'pi':
        session['model_provider'] = None
        for line in reversed(lines[-3:]):
            match = PI_FOOTER.search(line)
            if match and match[2] not in ('no-model', 'unknown'):
                session.update(model_provider=match[1], model=match[2], effort=match[3])
                break
        return
    label, effort = None, None
    if agent in ('claude', 'codebuddy'):
        label, effort = welcome_model_status(agent, lines, complete_history=session.get('history_complete', True))
    if agent in ('codex', 'codebuddy'):
        for line in reversed(lines[-2:]):
            match = MODEL_FOOTER.fullmatch(line)
            if match:
                label, effort = match.groups()
                break
    if label:
        key = re.sub(r'\s+', '', label).lower()
        label = next((o['id'] for o in models()[agent]['models']
                      if key in (re.sub(r'\s+', '', o['label']).lower(), o['id'].lower())), label.lower())
    session.update(model=label, effort=effort.lower() if effort else None)


def send_keys(name, *keys, pause=0.12):
    for key in keys:
        tmux('send-keys', '-t', target(name), key)
        time.sleep(pause)


def send_text(name, text):
    """Bracketed paste keeps a multi-line message one message; Enter follows once the CLI has taken it in."""
    buffer = 'agent-chat-' + secrets.token_hex(4)
    tmux('load-buffer', '-b', buffer, '-', data=text)
    tmux('paste-buffer', '-p', '-d', '-b', buffer, '-t', target(name))
    time.sleep(0.5 if len(text) < 2000 else 1.0)
    tmux('send-keys', '-t', target(name), 'Enter')


def wait_for(name, pattern, timeout=6.0, *, after=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = screen(name)
        if after:
            text = text.rsplit(after, 1)[-1]
        if re.search(pattern, text):
            return text
        time.sleep(0.2)
    raise RuntimeError('菜单没有出现，CLI 可能正忙；请稍后再试，或用方向键手动操作')


def cursor_line(name):
    # The menu is the lowest thing on the pane; earlier prompts of the conversation sit above it.
    found = ''
    for line in screen(name).splitlines():
        match = CURSOR.match(line)
        if match and not line.strip().startswith(('> /', '❯ /', '› /')):
            found = match.group(1)
    return found


def walk_to(name, label, *, pattern=None):
    """Find the menu row by its label so reordering cannot select a neighbour."""
    match = re.compile(pattern or re.escape(label), re.I).match

    def hit():
        return match(cursor_line(name).rstrip())
    for _ in range(30):
        if hit():
            return
        send_keys(name, 'Up', pause=0.06)
    for _ in range(60):
        if hit():
            return
        send_keys(name, 'Down', pause=0.08)
    send_keys(name, 'Escape')
    raise RuntimeError('本机 CLI 的菜单里没有「' + label + '」，请重新打开选项或用方向键手动选择')


def pi_editor_text(text):
    """Read the plain editor above Pi's slash-command suggestions and status footer."""
    lines = text.splitlines()
    borders = [i for i, line in enumerate(lines) if re.fullmatch(r'─{8,}', line.strip())]
    if len(borders) >= 2:
        start, end = borders[-2:]
        return '\n'.join(line.rstrip() for line in lines[start + 1:end]).strip('\n')
    return None


def slash(name, command, *, agent=None, before_enter=None):
    """Type a slash command into an empty input box. If a draft is already sitting there (typed in the
    terminal, or a message the CLI has not taken yet), the command would be glued onto it and sent as a
    prompt -- seen with Codex on 2026-11-14 -- so what was typed is taken back and the action refused."""
    if agent == 'agy':
        session = find_session(name)
        if session['agent'] != agent or command != AGENTS[agent]['new']:
            raise RuntimeError('Antigravity 不支持这项操作。')
        result = ask_agy(session, 'new')
        if before_enter and not result.get('error'):
            before_enter()
        if result.get('error'):
            raise RuntimeError(result['error'])
        return
    before = screen(name)
    if agent == 'pi' and busy(before, agent):
        raise RuntimeError('Pi 正在处理消息，请等这轮结束后再试')
    if choice_menu(before) and not input_box_open(before, agent):
        raise RuntimeError('CLI 正停在选择菜单里，请先在输入框回复或在终端里选完，再切换')
    if agent == 'pi' and pi_editor_text(before) != '':
        raise RuntimeError('Pi 输入框里有草稿或当前界面无法操作，请返回空白输入框后再试')
    tmux('send-keys', '-t', target(name), '-l', command)
    time.sleep(0.4)
    after = screen(name)
    if agent == 'pi':
        ready = pi_editor_text(after) == command
    elif agent == 'codex' and command == '/compact':
        ready = any(line.strip() == '› ' + command for line in after.rstrip().splitlines()[-12:])
    else:
        ready = any(re.fullmatch(r'[│|]?\s*[❯›>]\s*' + re.escape(command) + r'(\s.*)?', line.strip())
                    for line in after.splitlines() if command in line)
    if not ready:
        send_keys(name, *(['BSpace'] * len(command)), pause=0.02)
        raise RuntimeError('输入框里有还没发送的内容，请先发送或清空后再试')
    if before_enter:
        before_enter()
    tmux('send-keys', '-t', target(name), 'Enter')


PI_MODEL_ROW = re.compile(r'^([→ ]) (✓ )?\s*([\w./:-]+)(?: \(.*\))? \[([\w.-]+)\](?: · default)?\s*$')
PI_EFFORT_ROW = re.compile(r'^([→ ]) (✓ )?\s*(off|minimal|low|medium|high|xhigh|max|ultra)\s{2,}(.+)$')


def pi_picker(text):
    """Read the live selector between Pi's editor borders, not mentions in old chat output."""
    editor = pi_editor_text(text)
    if not editor or not re.search(r'to select.*to set as default', ' '.join(editor.splitlines()), re.I):
        return None
    lines = editor.splitlines()
    kind = 'effort' if 'Thinking Level' in [line.strip() for line in lines] else 'model'
    options, cursor = [], None
    for line in lines:
        match = (PI_MODEL_ROW if kind == 'model' else PI_EFFORT_ROW).fullmatch(line)
        if not match:
            continue
        marker, current, value, detail = match.groups()
        id_ = detail + '/' + value if kind == 'model' else value
        if marker == '→':
            cursor = len(options)
        options.append({'id': id_, 'label': value, 'detail': detail.strip(), 'current': bool(current)})
    if kind == 'model' and not options and not any('models from configured providers' in line or line.startswith('Scope: ') for line in lines):
        return None
    pages = next((line.strip()[1:-1] for line in lines if re.fullmatch(r'\s*\(\d+/\d+\)\s*', line)), '')
    return {'kind': kind, 'options': options, 'cursor': cursor, 'position': pages}


def pi_picker_for_display(menu, raw):
    """Keep all native rows for arrow-key navigation. Only the web and Telegram menus merge aliases."""
    if menu['kind'] != 'effort':
        return menu
    status = {'agent': 'pi', 'state': 'idle'}
    update_agent_status(status, clean(raw))
    if status['model'] != ASTRA_63:
        return menu
    options = menu['options']
    for item in options:
        item['label'] = ASTRA_EFFORT_LABELS.get(item['id'], item['label'])
    # Pi 1.10's openai-codex provider sends "low" for both "minimal" and "low" on this model.
    by_id = {item['id']: item for item in options}
    if 'minimal' in by_id and 'low' in by_id:
        low, minimal = by_id['low'], by_id['minimal']
        low['current'] = low['current'] or minimal['current']
        cursor = options[menu['cursor']] if menu['cursor'] is not None else None
        options.remove(minimal)
        if cursor:
            menu['cursor'] = options.index(low if cursor is minimal else cursor)
    return menu


def handle_pi_picker(name, kind, body):
    raw = screen(name)
    menu = pi_picker(raw)
    operation = body.get('op', 'open')
    if operation == 'cancel':
        if menu and menu['kind'] == kind:
            send_keys(name, 'Escape')
        return {}
    if operation == 'open' and not menu:
        slash(name, '/model' if kind == 'model' else '/thinking', agent='pi')
        for _ in range(20):
            raw = screen(name)
            menu = pi_picker(raw)
            if menu:
                break
            time.sleep(.1)
    if not menu or menu['kind'] != kind:
        raise RuntimeError('Pi 选择菜单未打开或已经变化，请关闭弹窗后重试')
    if operation == 'open':
        return pi_picker_for_display(menu, raw)
    if operation in ('prev', 'next'):
        send_keys(name, 'PageUp' if operation == 'prev' else 'PageDown')
        raw = screen(name)
        updated = pi_picker(raw)
        if not updated or updated['kind'] != kind:
            raise RuntimeError('Pi 菜单已经关闭，请重新打开')
        return pi_picker_for_display(updated, raw)
    if operation != 'select' or not isinstance(body.get('id'), str):
        raise ValueError('invalid picker operation')
    requested = body['id']
    for _ in range(10):
        if not menu or menu['kind'] != kind or menu['cursor'] is None:
            break
        index = next((i for i, item in enumerate(menu['options']) if item['id'] == requested), None)
        if index is None:
            break
        if index == menu['cursor']:
            send_keys(name, 'Enter')  # Pi's Ctrl+S, deliberately not used, changes the global default.
            for _ in range(20):
                raw = screen(name)
                if not pi_picker(raw) and pi_editor_text(raw) == '':
                    status = {'agent': 'pi', 'state': 'idle'}
                    update_agent_status(status, clean(raw))
                    expected = requested.split('/', 1)[1] if kind == 'model' else requested
                    if status[kind] == expected:
                        return {}
                time.sleep(.1)
            raise RuntimeError('未能从 Pi 确认切换结果，请查看对话顶部或终端')
        send_keys(name, 'Up' if index < menu['cursor'] else 'Down')
        menu = pi_picker(screen(name))
    raise RuntimeError('Pi 菜单的选项已变化，请关闭弹窗后重试')


def codex_options(session):
    rows = model_catalogs.codex_models(AGENTS['codex']['command'], Path.home())
    if not rows:
        raise RuntimeError('Codex 未返回可用模型，请检查 CLI 登录状态后重试')
    try:
        choices = [{'id': row['model'], 'label': row['displayName'],
                    'effort_ids': [item['reasoningEffort'] for item in row['supportedReasoningEfforts']]}
                   for row in rows]
    except (KeyError, TypeError) as exc:
        raise RuntimeError('Codex 模型目录格式无法识别') from exc
    current = dict(session)
    update_agent_status(current, clean(screen(session['name'])))
    key = re.sub(r'\s+', '', current['model'] or '').lower()
    selected = next((option for option in choices
                     if key in (option['id'].lower(), re.sub(r'\s+', '', option['label']).lower())), None)
    levels = selected['effort_ids'] if selected else {level for option in choices for level in option['effort_ids']}
    efforts = [level for level in models()['codex']['efforts'] if level['id'] in levels]
    note = '仅本会话生效；max/ultra 消耗额度更快'
    if selected and selected['id'] == ASTRA_63:
        for level in efforts:
            level['label'] = ASTRA_EFFORT_LABELS[level['id']]
        costly = [level['label'] for level in efforts if level['id'] in ('max', 'ultra', 'persistent')]
        note = '仅本会话生效'
        if costly:
            note += '。' + '、'.join(costly) + ' 可能更快消耗额度。'
    if not selected:
        note += '。当前模型未识别，可选档位以终端菜单为准。'
    return {'models': choices, 'efforts': efforts,
            'current': {'model': selected['id'] if selected else None, 'effort': current['effort']},
            'effort_note': note}


def agy_options(session, kind, value=None):
    """Preview a menu or validate and apply a choice under the caller's session lock."""
    state = ask_agy(session, 'status')
    if 'error' in state:
        raise RuntimeError(state['error'])
    if state['working']:
        raise RuntimeError('Antigravity 正在回答，请等这一轮结束。')
    if 'model' not in state:
        raise RuntimeError('这是旧版 Antigravity 会话，请新建会话后切换。')
    command, cwd = AGENTS['agy']['command'], DATA.resolve() / 'agy' / 'workspace'
    model, effort = state['model'], state['effort']
    extra = {}
    if kind == 'model':
        choices = model_catalogs.agy_models(command, cwd)
        if value is None:
            current = {'model': model, 'effort': effort} if model else model_catalogs.agy_selection(command, cwd)
            return {'models': choices, 'current': current}
        if not any(item['id'] == value for item in choices):
            raise RuntimeError('Antigravity 模型列表已变化，请重新选择。')
        selection = model_catalogs.agy_selection(command, cwd, value, effort if value == model else None)
        if session.get('agy_native'):
            extra['catalog'] = {item['label'].lower(): item['id'] for item in choices}
    else:
        options = model_catalogs.agy_efforts(command, cwd, model, effort)
        if value is None:
            return options
        if not any(item['id'] == value for item in options['efforts']):
            raise RuntimeError('Antigravity 当前模型不支持这个档位，请重新选择。')
        if not model:
            model = model_catalogs.agy_selection(command, cwd)['model']
        selection = model_catalogs.agy_selection(command, cwd, model, value)
    result = ask_agy(session, 'select', **selection, **extra)
    if 'error' in result:
        raise RuntimeError(result['error'])
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} agy {kind} selected=1", flush=True)


def model_options(session):
    agent = session['agent']
    if agent == 'agy':
        return agy_options(session, 'model')
    if agent == 'codex':
        return codex_options(session)
    cwd = tmux('display-message', '-p', '-t', target(session['name']), '#{pane_current_path}').rstrip('\n')
    if not cwd:
        raise RuntimeError('无法读取当前会话的工作目录')
    launch = AGENTS[agent]['command']
    try:
        if agent == 'claude':
            choices = [{'id': row['value'], 'label': row['displayName']}
                       for row in model_catalogs.claude_models(launch, cwd) if row['value'] != 'default']
        else:
            choices = [{'id': row['modelId'], 'label': row['modelId']}
                       for row in model_catalogs.codebuddy_models(launch, cwd)]
    except (KeyError, TypeError) as exc:
        raise RuntimeError('CLI 模型目录格式无法识别') from exc
    if not choices:
        raise RuntimeError('CLI 未返回可用模型，请检查登录状态后重试')
    current = dict(session)
    update_agent_status(current, clean(capture(session['name'])))
    key = (current['model'] or '').lower()
    selected = next((row['id'] for row in choices if key in (row['id'].lower(), row['label'].lower())), None)
    return {'models': choices, 'current': {'model': selected}}


# Every switch below is made for the session only where the CLI offers that. The plain commands
# (/model <name>, /effort <level>, a digit or Enter in the menus) rewrite the CLI's saved default
# for every other session on this Mac -- found while probing on 2026-11-14.

def set_model(session, model):
    name, agent = session['name'], session['agent']
    if agent == 'agy':
        if not isinstance(model, str):
            raise ValueError('unknown model')
        return agy_options(session, 'model', model)
    # CodeBuddy 2.187 opens its model menu mid-answer but ignores Enter there, so the menu stayed open
    # (2026-12-06). Claude and Codex switch mid-answer; Pi is refused in slash().
    if agent == 'codebuddy' and busy(screen(name), agent):
        raise RuntimeError('CodeBuddy 正在回答，回答中切不了模型；等这轮答完再切')
    options = model_options(session)
    option = next((m for m in options['models'] if m['id'] == model), None)
    if not option:
        raise ValueError('unknown model')
    label = option['label']
    literal = re.escape(label)
    if agent == 'claude':
        slash(name, '/model')
        menu = wait_for(name, r'Select model')
        label_pattern = literal + r'(?=\s{2,}|\s+✔|$)'
        if not re.search(r'^\s*(?:❯\s*)?\d+\.\s+' + label_pattern, menu, re.I | re.M) and '▸' in menu:
            walk_to(name, 'More models', pattern=r'▸\s+More models\b')
            send_keys(name, 'Enter')
            wait_for(name, r'▾\s+More models')
        walk_to(name, label, pattern=label_pattern)
        wait_for(name, r's\s+to\s+use\s+this\s+session\s+only')
        send_keys(name, 's')
        changed = r'⎿\s+Set model to\s+' + literal + r'(?=\s|$)'
        reply = wait_for(name, changed + r'|Switch model\?|Manage usage credits', after='❯ /model')
        if 'Manage usage credits' in reply:
            send_keys(name, 'Escape')
            raise RuntimeError(f'{label} 需要 Claude 用量积分，当前会话未切换')
        if 'Switch model?' in reply:
            send_keys(name, 'Enter')
            wait_for(name, changed, after='❯ /model')
    elif agent == 'codex':
        # Newer pickers separate the model name and its description with column padding.
        label_pattern = literal + r'(?: \(current\))?(?=\s{2,}|$)'
        slash(name, '/model')
        wait_for(name, r'Select Model')
        walk_to(name, label, pattern=label_pattern)
        send_keys(name, 'Enter')
        wait_for(name, r'Select Reasoning Level')
        effort = next((e for e in options['efforts']
                       if e['id'] == options['current']['effort'] and e['id'] in option['effort_ids']), None)
        if effort:
            try:
                walk_to_level(name, effort['menu'])
            except RuntimeError:
                if 'Select Reasoning Level' not in screen(name):
                    slash(name, '/model'); wait_for(name, r'Select Model'); walk_to(name, label, pattern=label_pattern)
                    send_keys(name, 'Enter'); wait_for(name, r'Select Reasoning Level')
        send_keys(name, 's')
    else:
        slash(name, '/model')
        wait_for(name, r'Select Model')
        if "this session only" not in screen(name):
            send_keys(name, 'Tab')
        wait_for(name, r'this session only')
        walk_to(name, label, pattern=literal + r'(?=\s|$)')
        send_keys(name, 'Enter')
        switched = r'Switched this session to'
        try:
            reply = wait_for(name, switched + r'|Select Reasoning Level', after='> /model')
            if 'Select Reasoning Level' in reply:
                # CodeBuddy adds this step for some models. Apply its highlighted level in Session scope.
                send_keys(name, 'Enter')
                wait_for(name, switched, after='> /model')
        except RuntimeError:
            # A menu left open takes the next message's Enter as its answer.
            if re.search(r'Select Model|Select Reasoning Level', screen(name)):
                send_keys(name, 'Escape')
                raise RuntimeError('CodeBuddy 没有确认切换，已关掉模型菜单') from None
            raise
    remember(name, model=model)


def walk_to_level(name, menu):
    """Codex keeps Max and Ultra behind "More reasoning…" (models.json gives them a two-step menu path).
    If the model lacks the level, walk_to escapes the submenu, leaving the reasoning menu open."""
    if isinstance(menu, list):
        walk_to(name, menu[0])
        send_keys(name, 'Enter')
        wait_for(name, r'Advanced Reasoning')
        try:
            walk_to(name, menu[1])
        except RuntimeError:
            wait_for(name, r'Select Reasoning Level')
            raise
    else:
        walk_to(name, menu)


def set_effort(session, effort):
    name, agent = session['name'], session['agent']
    if agent == 'agy':
        if not isinstance(effort, str):
            raise ValueError('unknown effort')
        return agy_options(session, 'effort', effort)
    levels = (codex_options(session) if agent == 'codex' else models()[agent])['efforts']
    option = next((e for e in levels if e['id'] == effort), None)
    if not option:
        raise ValueError('unknown effort')
    if agent == 'claude':
        slash(name, '/effort')
        wait_for(name, r'to adjust')
        send_keys(name, *(['Left'] * len(levels)), *(['Right'] * levels.index(option)), pause=0.1)
        send_keys(name, 's')
    elif agent == 'codex':
        slash(name, '/model')
        wait_for(name, r'Select Model')
        send_keys(name, 'Enter')  # the cursor starts on the current model
        wait_for(name, r'Select Reasoning Level')
        walk_to_level(name, option['menu'])
        send_keys(name, 's')
    else:
        # CodeBuddy has no session-only effort: this one is saved as its default (the page says so).
        slash(name, '/effort ' + option['id'])
        # Each model takes only some levels; CodeBuddy answers the others with "max is not supported by the
        # current model. Supported: high." and keeps the old level.
        try:
            reply = wait_for(name, r'reasoning effort set to|not supported', after='> /effort')
        except RuntimeError:
            raise RuntimeError('CodeBuddy 没有回应 /effort，请看一眼屏幕') from None
        refused = re.search(r'\w[^\n]*not supported[^\n]*', reply)
        if refused:
            raise RuntimeError('没切：' + refused.group(0).strip())
    remember(name, effort=effort)


def remember(name, **fields):
    with state_lock:
        meta = load('sessions.json', {})
        meta.setdefault(name, {}).update(fields)
        save('sessions.json', meta)


def agy_projects():
    choices = [str(Path.home().resolve())]
    choices.extend(s.get('project') for s in load('sessions.json', {}).values() if s.get('agent') == 'agy')
    try:
        choices.extend(agy_native.project_settings(Path.home()).get('trustedWorkspaces', []))
    except (OSError, ValueError):
        pass
    projects = []
    for value in choices:
        try:
            path = str(agy_native.project(value))
        except ValueError:
            continue
        if path not in projects:
            projects.append(path)
    return projects[:10]


PRIVATE_TRUST_SECONDS = 120
PANE_IDENTITY = '#{pid}:#{start_time}:#{session_id}:#{pane_id}:#{pane_pid}'


def discard_private_start(name, run, ident):
    """Only this launch's unattached, never handed-off candidate. Keep the project and journal."""
    current = tmux('display-message', '-p', '-t', target(name),
                   PANE_IDENTITY + '\t#{AC_PRIVATE}\t#{session_attached}\t#{session_windows}\t#{window_panes}',
                   check=False).rstrip('\n')
    fields = current.split('\t')
    if fields[0].strip(':'):
        if fields != [ident, run, '0', '1', '1']:
            print('AgentsBot startup: retained changed or attached candidate', flush=True)
            return
        # The immutable pane id cannot address a replacement session with the same name.
        tmux('kill-pane', '-t', ident.split(':')[3])
    with state_lock:
        meta = load('sessions.json', {})
        if meta.get(name, {}).get('private_run') == run:
            del meta[name]
            save('sessions.json', meta)
    print('AgentsBot startup: discarded=1', flush=True)


def await_private_start(name, run, base, ident):
    pid = int(ident.rsplit(':', 1)[1])
    pane = hashlib.sha256(ident.encode()).hexdigest()[:24]
    deadline, waiting = time.monotonic() + 15, False
    while time.monotonic() < deadline:
        current = tmux('display-message', '-p', '-t', target(name),
                       PANE_IDENTITY + '\t#{AC_PRIVATE}\t#{@agent-chat-pi-id}\t#{@agent-chat-pi-cwd}\t#{@agent-chat-pi-session}',
                       check=False).rstrip('\n').split('\t')
        if current[:2] != [ident, run]:
            raise RuntimeError('私人 Pi 启动窗口已退出或变化，未接管。')
        if (len(current) == 5 and recovery.ID.fullmatch(current[2]) and current[3] == str(base / 'project')
                and Path(current[4]).parent == base / 'sessions' and current[4].endswith(current[2] + '.jsonl')):
            remember(name, private_pane=pane, private_pid=pid)
            if find_session(name).get('dialog') == base.name:
                print('AgentsBot startup: verified=1 trust_prompt=%d' % waiting, flush=True)
                return name
            break
        if not waiting and not current[2] and 'Trust project folder?' in screen(name):
            # User alone answers the native menu. Keep this window out of both Bot scanners.
            waiting = True
            deadline = time.monotonic() + PRIVATE_TRUST_SECONDS
            channel = getattr(bridge, 'personal', None)
            if channel and channel.verified.is_set():
                channel.trust_waits.add(name)
                channel.notice(None, '私人 Pi 需要确认项目资源。请在 %d 秒内用 Termius 打开 %s，'
                               '在原提示选择是否信任。按 Esc 可本次不加载项目资源。无需重复新建或恢复。'
                               % (PRIVATE_TRUST_SECONDS, name))
        time.sleep(.2)
    if waiting:
        raise telegram_bridge.Refused('私人 Pi 项目确认超时，未接管。请在准备好操作原终端后重试。')
    raise RuntimeError('私人 Pi 尚未完成身份核对，未接管。')


def create_private(nickname, *, candidate=None, resume=None, account=None):
    channel = getattr(bridge, 'personal', None)
    if channel and channel.trust_waits and not candidate:
        raise telegram_bridge.Refused('私人 Pi 正在等待项目确认，请先处理主聊天里的提示。')
    dialog = resume[0]['dialog'] if resume else secrets.token_hex(12)
    base = private_pi.folder(Path.home(), dialog)
    with private_actions.brain(Path.home()).locked() as db:
        private_actions.brain(Path.home()).active(db,dialog)
        account = account or private_accounts.ref_for(db,dialog)
        if account and account not in {private_accounts.Binding(**v).ref for v in db.get('accounts',{}).get('slots',{}).values()}:
            raise telegram_bridge.Refused('话题原账号已变更，需核对。')
    if not resume:
        base.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        base.mkdir(mode=0o700)
    run = secrets.token_hex(12)
    name = 'assistant-' + run[:12]
    # Register the intent before the pane becomes visible to either scanner.
    remember(name, agent='pi', nickname=(nickname or '').strip()[:40] or '私人助手',
             private_run=run, dialog=dialog, native_pi=True, account=account)
    command = AGENTS['pi']['command']
    if resume:
        command = recovery.resume_command(command, 'pi', *resume)
    else:
        command = private_profiles.launch(private_actions.brain(Path.home()),AGENTS['pi'].get('private_command', command))
    args = private_pi.command(base, command, account)
    env = ['-e', 'AC_PRIVATE=' + run]
    if candidate:
        env += ['-e', 'AC_RECOVERY=' + candidate]
    ident = tmux('new-session', '-d', '-s', name, '-x', str(PANE_WIDTH), '-y', '50',
                 '-P', '-F', PANE_IDENTITY,
                 '-c', str(Path.home()), *env, 'zsh', '-ic', 'exec ' + shlex.join(map(str, args))).strip()
    try:
        return await_private_start(name, run, base, ident)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError, telegram_bridge.Refused):
        discard_private_start(name, run, ident)
        raise
    finally:
        if channel:
            channel.trust_waits.discard(name)


def create_session(agent, nickname, *, candidate=None, resume=None, project=None, account=None):
    if agent != SHELL_ONLY and agent not in AGENTS:
        raise ValueError('unknown agent')
    nickname = (nickname or '').strip()[:40]
    # Keep the display nickname, but never create a tmux target the API and bridge cannot look up.
    supplied_name = re.sub(r'[\s.:]+', '-', nickname).strip('-')
    if nickname and (not NAME_RE.fullmatch(supplied_name) or supplied_name.startswith('assistant-')):
        supplied_name = 'web-' + agent + '-' + secrets.token_hex(3)

    work = agy_native.project(project) if agent == 'agy' and project is not None else None
    launch_args = ['-c', str(work) if work else resume[0]['cwd'] if resume else str(Path.home())]
    if candidate:
        launch_args += ['-e', 'AC_RECOVERY=' + candidate]
    prefix = 'zsh' if agent == SHELL_ONLY else agent
    chosen_account = account
    if agent != SHELL_ONLY:
        command = AGENTS[agent]['command']
        if resume and agent != 'agy':
            command = recovery.resume_command(command, agent, *resume)
        if agent == 'pi':
            command += ' --extension ' + shlex.quote(str(ROOT / 'pi-session-status.ts'))
            if chosen_account is None:
                chosen_account = private_accounts.active_ref_if_exists(Path.home())
            if chosen_account:
                import account_login
                command = 'exec ' + shlex.join(map(str, account_login.pi_command(command, chosen_account)))
        elif agent == 'codex':
            if chosen_account is None:
                chosen_account = (resume[0].get('codex_account') if resume
                                  else private_accounts.active_ref_if_exists(Path.home()))
            if chosen_account and chosen_account.startswith('B:'):
                import account_login
                command = account_login.codex_command(private_actions.brain(Path.home()), command, chosen_account)
        elif work:
            command = agy_native.launcher(DATA.resolve() / 'agy', shlex.split(command), work,
                                          resume[0] if resume else None)
        elif agent == 'agy':
            args = [sys.executable, str(ROOT / 'agy_session.py'), str(DATA.resolve() / 'agy'), *shlex.split(command)]
            command = 'exec ' + shlex.join(args)
        launch_args = ['-x', str(PANE_WIDTH), '-y', '50', *launch_args, 'zsh', '-ic', command]

    # tmux checks the name at creation, including races with other requests or terminals.
    for _ in range(10):
        name = supplied_name or prefix + '-' + ''.join(secrets.choice(string.ascii_lowercase) for _ in range(3))
        try:
            tmux('new-session', '-d', '-s', name, *launch_args)
        except RuntimeError as error:
            if str(error) != f'duplicate session: {name}':
                raise
            if nickname:
                raise RuntimeError(f'已有同名 tmux 会话「{name}」，请换个昵称') from error
        else:
            break
    else:
        raise RuntimeError('暂时无法生成不重复的会话昵称，请重试或填写昵称')

    if agent == SHELL_ONLY:
        remember(name, nickname=nickname or name)
        return name
    extra = {'project': str(work)} if work else {}
    if chosen_account:
        extra['account'] = chosen_account
    remember(name, agent=agent, nickname=nickname or name, **extra)
    if not candidate and agent not in ('pi', 'agy'):
        threading.Thread(target=accept_trust_prompt, args=(name,), daemon=True).start()
    return name


def close_session(name):
    tmux('kill-session', '-t', '=' + name)
    with state_lock:
        meta = load('sessions.json', {}); meta.pop(name, None); save('sessions.json', meta)


def accept_trust_prompt(name):
    """Claude and CodeBuddy ask on every start in ~ whether the folder is trusted, and Claude's default
    answer is to exit: the first chat message's Enter used to close the new session. The user chose ~ as
    the working directory, so the prompt is answered with trust for this folder only."""
    lock = session_lock(name)
    with lock:
        for _ in range(40):
            time.sleep(0.5)
            try:
                text = screen(name)
            except RuntimeError:
                return
            if answer_trust_prompt(name, text):
                return
            if re.search(r'bypass permissions on|Ask Codex to do anything', text):
                return


TRUST_PROMPTS = ('Yes, I trust this folder', 'Trust folder only')


def answer_trust_prompt(name, text):
    """Choose trust when the start-up question is on screen; False when it is not there."""
    if 'Yes, I trust this folder' in text:
        walk_to(name, 'Yes, I trust this folder'); send_keys(name, 'Enter'); return True
    if 'Trust folder only' in text:
        if cursor_line(name).startswith('Trust folder only'): send_keys(name, 'Enter')
        return True
    return False


def clear_trust_prompt(name):
    """The start-up thread stops watching after 20 s. A message sent while the question is still up
    used to answer it: its Enter picked Claude's default "No, exit" and the session closed
    (2026-11-21), so the question is answered here before any text goes in."""
    if not answer_trust_prompt(name, screen(name)):
        return
    deadline = time.time() + 10
    while time.time() < deadline:
        time.sleep(0.3)
        if not any(prompt in screen(name) for prompt in TRUST_PROMPTS):
            time.sleep(1.0)  # the input box comes up just after the question clears
            return
    raise RuntimeError('未发送：信任此目录的提示还没关掉，请用方向键选信任后重发')


def deliver_message(name, body, session=None):
    """Called under the session lock, by both text sends and completed voice uploads."""
    text, message_id = str(body.get('text') or ''), str(body.get('id') or '')
    if not text.strip():
        return 400, {'error': '内容为空'}
    with state_lock:
        sent = seen_messages.setdefault(name, [])
        if message_id and message_id in sent:
            return 200, {'duplicate': True}
    from_voice = 'voice_session' in body
    if from_voice:
        # A released recording is not permission to type into a Shell or a replacement session.
        session = find_session(name)
        source = body['voice_session']
        if (not isinstance(source, dict) or not session['agent'] or session['dead']
                or not session['_agent_process'] or session['state'] == 'exited'
                or source.get('agent') != session['agent'] or source.get('created') != session['created']
                or (bridge or source.get('run')) and source.get('run') != session.get('run')
                or bridge and session.get('candidate') in bridge.recovery.candidates()
                or bridge and 'binding' in source and source['binding'] != (bridge.web_binding(session) or '')):
            return 409, {'code': 'VOICE_SESSION_CHANGED', 'error': 'Agent 会话已变化，语音文字未发送。'}
    # Do not let paste, batch, a caption or transcription become an unconfirmed TUI command.
    if session.get('read_only'):
        return 409, {'error': '不是平台工作会话，请在原终端操作。'}
    if session.get('private'):
        if agy_login.looks_like_code(text):
            return 400, {'error': agy_login.PRIVATE}
        if session['attached'] or text.lstrip().startswith('!'):
            return 409, {'error': '请断开接管终端后发送普通消息，不接受直接执行 Shell 命令。'}
        text = private_pi.receive(Path(session['project']), UPLOADS, text)
    if session['agent'] and session['agent'] != 'agy' and (
            re.match(r'^/[\w-]+(?![\w/-])', text.lstrip()) or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', text)):
        return 409, {'error': '请从「命令」菜单或 Telegram /commands 使用支持的命令，不支持直接透传。'}
    if bridge:
        bridge.recovery.before_input(bridge.web_topic(session), 'send')
    if session['agent'] == 'agy':
        if agy_login.looks_like_code(text) or text.strip().startswith('/login '):
            return 400, {'error': agy_login.PRIVATE}
        if text.strip() in ('/login', 'agy login'):
            return 409, {'error': '请刷新网页，点 AGY 对话上方的「登录」。'}
        result = ask_agy(session, 'send', text=text)
        if result.get('error'):
            return 409, result
        with state_lock:
            sent.append(message_id); del sent[:-200]
        return 200, ({'queued': result['queued']} if result.get('queued') else {})
    view = screen(name) if from_voice or session['agent'] in ('codex', 'pi') else ''
    if session['agent'] == 'codex':
        if codex_warnings_view(view):
            return 409, {'code': 'CODEX_WARNINGS_OPEN', 'error': '未发送。请点「Esc」退出 Codex 警告面板后重发。'}
        if codex_usage_view(view):
            return 409, {'code': 'CODEX_USAGE_OPEN', 'error': '未发送。请点「Esc」退出 Codex 用量页后重发。'}
    if session['agent'] == 'pi' and pi_picker(view):
        return 409, {'code': 'PI_PICKER_OPEN', 'error': '未发送。请点 Esc 退出 Pi 选择菜单后重发。'}
    if from_voice and choice_menu(view) and not input_box_open(view, session['agent']):
        return 409, {'code': 'VOICE_CHOICE_OPEN', 'error': 'Agent 正在等你选菜单；处理后再重试发送语音文字。'}
    if session['agent'] in ('claude', 'codebuddy'):
        clear_trust_prompt(name)
    with state_lock:
        sent.append(message_id); del sent[:-200]
    send_text(name, text)
    return 200, {}


# ---- chat page output -----------------------------------------------------------------------------
# Away from home the phone reaches this Mac over Tailscale, often through a slow relay, and the scrollback the
# chat page shows is 100–200 KB, while ssh into the same tmux moves one screen. So a chat with nothing on the
# page yet gets the end of the pane first, a poll gets only what changed since the copy the page holds, and
# responses are gzipped (Tailscale Serve passes them through as they are) (2026-11-29).
FIRST_LINES = 150
OUTPUT_VERSIONS = 4    # per session: the copies the pages polling it hold
OUTPUT_SESSIONS = 16
recent_output = {}     # name -> {version: text}; least recently polled session first


def keep_output(name, version, text):
    with state_lock:
        versions = recent_output.pop(name, {})
        versions.pop(version, None)
        versions[version] = text
        while len(versions) > OUTPUT_VERSIONS:
            del versions[next(iter(versions))]
        recent_output[name] = versions
        while len(recent_output) > OUTPUT_SESSIONS:
            del recent_output[next(iter(recent_output))]


def kept_output(name, version):
    with state_lock:
        return recent_output.get(name, {}).get(version)


def common_run(a, start, b):
    """How many lines from a[start] on equal the start of b; galloping, so a short match costs little."""
    limit = min(len(a) - start, len(b))
    matched, size = 0, 1
    while size <= limit and a[start:start + size] == b[:size]:
        matched, size = size, size * 2
    missed = min(size, limit + 1)
    while missed - matched > 1:
        mid = (matched + missed) // 2
        if a[start:start + mid] == b[:mid]:
            matched = mid
        else:
            missed = mid
    return matched


def output_patch(old, new):
    """`new` as a run of `old`'s lines plus the lines after it: old[drop:drop + keep] + tail == new, in lines.
    The pane changes at its end; once the history is longer than HISTORY_LINES, lines also leave the top."""
    a, b = old.split('\n'), new.split('\n')
    drop = keep = 0
    start = 0
    while True:
        try:  # a run starting at or after len(a) - keep cannot be longer than the one found
            start = a.index(b[0], start, len(a) - keep)
        except ValueError:
            break
        run = common_run(a, start, b)
        if run > keep:
            drop, keep = start, run
        start += 1
    return {'drop': drop, 'keep': keep, 'tail': b[keep:]}


def output_reply(name, text, since, first, patch):
    """The page's text for a poll: all of it, what changed since the copy it holds, or the end first.
    `patch` is false for a page still running the script from before patches, which reads only full text."""
    version = hashlib.sha1(text.encode()).hexdigest()[:16]
    lines = text.split('\n')
    if first and not since and len(lines) > FIRST_LINES:
        return {'text': '\n'.join(lines[-FIRST_LINES:]), 'partial': True}
    old = kept_output(name, since) if patch and since and since != version else None
    keep_output(name, version, text)
    if since == version:
        return {'version': version}
    return {'version': version, **({'patch': output_patch(old, text)} if old is not None else {'text': text})}


# ---- http -----------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = 'AgentChat'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        if self.path.startswith('/api/') and '/output' not in self.path and self.command != 'GET':
            sys.stdout.write('%s %s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), self.command, self.path.split('?')[0]))
            sys.stdout.flush()

    def reply(self, code, body=None, content_type='application/json', headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body if body is not None else {}, ensure_ascii=False).encode()
        if len(data) > 1024 and 'gzip' in self.headers.get('Accept-Encoding', ''):
            data = gzip.compress(data, 6)
            headers = (*headers, ('Content-Encoding', 'gzip'), ('Vary', 'Accept-Encoding'))
        self.send_response(code)
        self.send_header('Content-Type', content_type + ('; charset=utf-8' if 'json' in content_type or 'text' in content_type or 'javascript' in content_type else ''))
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def token(self):
        cookie = SimpleCookie(self.headers.get('Cookie', ''))
        return cookie[COOKIE].value if COOKIE in cookie else None

    def body(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length > 200_000:
            raise ValueError('too large')
        return json.loads(self.rfile.read(length) or b'{}')

    def direct(self):
        return self.client_address[0] != HOST

    def refused(self):
        if self.direct() and not direct_allowed(self.client_address[0], self.connection.getsockname()[0], self.headers.get('Host')):
            self.reply(403, {'error': '只能通过本机或 Tailscale 地址（http://100.x.x.x:%d）访问' % PORT})
            return True
        return False

    def cookie_flags(self):
        # Secure cookies are not kept over plain HTTP; a direct tailnet request is plain HTTP by design.
        return '; Path=/; HttpOnly; SameSite=Strict' + ('' if self.direct() else '; Secure')

    def same_origin(self):
        origin = self.headers.get('Origin')
        host = self.headers.get('Host', '')
        return self.headers.get('X-Agent-Chat') == '1' and (not origin or origin.split('://', 1)[-1] == host)

    def login_id(self):
        return hashlib.sha256((self.token() or '').encode()).hexdigest()

    def badge_state(self):
        return {'badge': badges.status(self.login_id())} if badges and not self.direct() else {}

    def do_GET(self):
        if self.refused():
            return
        path = self.path.split('?')[0]
        static = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'application/javascript'), '/manifest.json': ('manifest.json', 'application/json'),
                  '/icon.svg': ('icon.svg', 'image/svg+xml'), '/apple-touch-icon.png': ('apple-touch-icon.png', 'image/png'),
                  '/push-worker.js': ('push-worker.js', 'application/javascript')}
        if path in static:
            name, kind = static[path]
            return self.reply(200, (ROOT / 'static' / name).read_bytes(), kind)
        if not path.startswith('/api/'):
            return self.reply(404, {'error': 'not found'})
        if path == '/api/me':
            return self.reply(200, {'login': login_valid(self.token()), 'password_set': bool(load('auth.json', {}).get('password'))})
        if not login_valid(self.token()):
            return self.reply(401, {'error': '请先登录'})
        try:
            if path == '/api/push':
                return self.reply(200, {'key': badges.key, **self.badge_state()} if badges and not self.direct() else {})
            if path == '/api/private-quota':
                owner = getattr(bridge,'personal',None)
                if not owner or not owner.verified.is_set() or owner.stopped.is_set():
                    return self.reply(409, {'error':'私人助手尚未核验。'})
                return self.reply(200, {'items':telegram_bridge.private_controls.waiting_cards(owner)})
            if path == '/api/accounts':
                import account_handoff
                name = parse_qs(self.path.partition('?')[2]).get('session', [''])[0]
                session = None
                if name:
                    try:
                        session = find_session(name)
                    except KeyError:
                        session = None
                owner = None
                bound = None
                if bridge and session:
                    owner = getattr(bridge, 'personal', None) if session.get('private') else getattr(bridge, 'work', bridge)
                    if owner and hasattr(owner, 'web_topic'):
                        bound = owner.web_topic(session)
                try:
                    result = account_handoff.usage(owner or bridge, session, bound, 'view', memory=private_actions.brain(Path.home()))
                except (private_actions.Conflict, telegram_bridge.Refused) as exc:
                    return self.reply(409, {'error': str(exc)})
                return self.reply(200, result)
            if path == '/api/archives':
                return self.reply(200, {'items': bridge.archives() if bridge else []})
            if path == '/api/sessions':
                rows = list_sessions()
                if bridge:
                    rows = bridge.recovery.visible(rows)
                for row in rows:
                    row.pop('candidate', None)
                    if bridge:
                        row['binding'] = bridge.web_binding(row)
                    if row['state'] == 'exited':
                        row.pop('_agent_process', None)
                        continue
                    text = session_snapshot(row, capture(row['name']))
                    reply = row.get('reply') or {}
                    if row['agent'] and row['agent'] not in ('pi', 'agy'):
                        # The text is read from the screen, its time from the CLI's record of the same message.
                        row['preview'], row['preview_at'] = last_request(drop_composer(text, row['agent'])), reply.get('asked_at')
                    # Once the agent has answered, the card shows the start of the answer until the user sends
                    # the next message (the user's choice, 2026-11-23).
                    if reply.get('excerpt') and row['state'] == 'idle':
                        row['preview'], row['preview_at'] = reply['excerpt'], reply['at']
                return self.reply(200, {'sessions': rows, 'agents': {k: v['label'] for k, v in AGENTS.items()},
                                        'options': models(), 'usage_supported': True,
                                        'assistant': bool(getattr(bridge, 'personal', None) and bridge.personal.verified.is_set()),
                                        'agy_projects': agy_projects() if AGY_WORK else None,
                                        'recoveries': bridge.recovery.cards() if bridge else [],
                                        'transcription_supported': voice_transcription.configuration(DATA) is not None,
                                        **self.badge_state()})
            match = re.fullmatch(r'/api/usage/(codex|claude|agy)', path)
            if match:
                agent = match.group(1)
                return self.reply(200, model_catalogs.usage(agent, AGENTS[agent]['command'], Path.home()))
            match = re.fullmatch(r'/api/sessions/([^/]+)/options', path)
            if match:
                session = find_session(match.group(1))
                if not session['agent'] or session['state'] == 'exited':
                    return self.reply(409, {'error': 'Agent 没有在这个会话里运行'})
                if session['agent'] == 'pi':
                    return self.reply(409, {'error': 'Pi 使用终端里的 /model 和 /thinking 菜单'})
                if session['agent'] == 'agy' and parse_qs(self.path.partition('?')[2]).get('kind') == ['effort']:
                    return self.reply(200, agy_options(session, 'effort'))
                return self.reply(200, model_options(session))
            match = re.fullmatch(r'/api/sessions/([^/]+)/voice', path)
            if match:
                name, message_id = unquote(match.group(1)), parse_qs(self.path.partition('?')[2]).get('id', [''])[0]
                with state_lock:
                    return self.reply(200, {'sent': message_id in seen_messages.get(name, []),
                                            'working': voice_working.get((name, message_id), 0) > 0})
            match = re.fullmatch(r'/api/sessions/([^/]+)/output', path)
            if match:
                session = find_session(match.group(1))
                if bridge and session.get('candidate') in bridge.recovery.candidates():
                    raise KeyError('not ready')
                session.pop('candidate', None)
                if bridge:
                    session['binding'] = bridge.web_binding(session)
                raw = capture(session['name'])
                cleaned = session_snapshot(session, raw)
                if session.get('agent') == 'pi':
                    # Only the page's copy: the menu check above must not read "› 1." in a message as a menu.
                    marked = mark_pi_messages(raw, *pi_user_messages(session['name']))
                    cleaned = clean(drop_pi_editor(marked) if session['state'] != 'exited' else marked)
                    cleaned = re.sub(r'(?m)^ *Session Info\s*\n(?: *Name: [^\n]*\n)?\s*File: [\s\S]{1,4096}?^ *ID: [0-9a-f-]{36}\s*\n(?=\s*Messages\s*\n)',
                                     'Session Info\n', cleaned)
                if session.get('agent') not in (None, 'agy') and session['state'] != 'exited':
                    cleaned = drop_composer(cleaned, session['agent'])
                # The phone polls every second; when the screen is unchanged only the small session header is sent.
                # The page asks with have=<version>; a page loaded before patches existed asks with since=.
                query = parse_qs(self.path.partition('?')[2])
                have = query.get('have', [''])[0]
                output = output_reply(session['name'], cleaned, have or query.get('since', [''])[0], 'first' in query, bool(have))
                return self.reply(200, {'session': session, **output, **self.badge_state()})
        except KeyError:
            return self.reply(404, {'error': '会话不存在或已关闭'})
        except Exception as exc:
            return self.reply(500, {'error': str(exc)[:300]})
        return self.reply(404, {'error': 'not found'})

    def do_POST(self):
        path = self.path.split('?')[0]
        voice = re.fullmatch(r'/api/sessions/([^/]+)/voice', path)
        try:
            if voice or path == '/api/transcribe':
                # Never reuse a connection with an unread or partial audio upload.
                self.close_connection = True
            if self.refused():
                return
            if not self.same_origin():
                return self.reply(403, {'error': 'forbidden'})
            if voice or path == '/api/transcribe':
                return self.transcribe(unquote(voice[1]) if voice else None)
            if path == '/api/upload':
                return self.upload()
            body = self.body()
            if path == '/api/login':
                return self.login(body)
            if path == '/api/setup':
                password = str(body.get('password') or '')
                if len(password) < MIN_PASSWORD:
                    return self.reply(400, {'error': '密码至少 %d 位' % MIN_PASSWORD})
                if not first_password(password):
                    return self.reply(409, {'error': '密码已经设置过了，请直接登录'})
                return self.logged_in(bool(body.get('remember')))
            if not login_valid(self.token()):
                return self.reply(401, {'error': '请先登录'})
            if path == '/api/logout':
                drop_login(self.token())
                badge = badges.disable(self.login_id()) if badges else None
                return self.reply(200, {'badge': badge} if badge else {},
                                  headers=[('Set-Cookie', COOKIE + '=; Max-Age=0' + self.cookie_flags())])
            if path in ('/api/private-review','/api/private-skills'):
                owner = getattr(bridge,'personal',None)
                if not owner or not owner.verified.is_set() or owner.stopped.is_set():
                    return self.reply(409, {'error':'私人助手尚未核验。'})
                try:
                    handler = skill_card.manage if path == '/api/private-skills' else private_inbox.execute
                    result = handler(owner,body)
                except private_actions.Conflict as exc:
                    return self.reply(409,{'error':str(exc)})
                return self.reply(200,result)
            if path == '/api/push':
                return self.push(body)
            if path == '/api/accounts':
                import account_handoff
                name = body.get('session')
                session = None
                if isinstance(name, str) and name:
                    try:
                        session = find_session(name)
                    except KeyError:
                        session = None
                owner = None
                bound = None
                if bridge and session:
                    owner = getattr(bridge, 'personal', None) if session.get('private') else getattr(bridge, 'work', bridge)
                    if owner and hasattr(owner, 'web_topic'):
                        bound = owner.web_topic(session)
                try:
                    result = account_handoff.usage(
                        owner or bridge, session, bound, body.get('op', 'view'),
                        memory=private_actions.brain(Path.home()),
                        slot=body.get('slot'), confirmed=bool(body.get('confirmed')))
                except (private_actions.Conflict, telegram_bridge.Refused) as exc:
                    return self.reply(409, {'error': str(exc)})
                return self.reply(200, result)
            if path == '/api/recovery':
                if not bridge or not isinstance(body.get('id'), str) or not isinstance(body.get('action'), str):
                    return self.reply(409, {'error': '恢复入口不可用，请刷新。'})
                try:
                    if body['id'].startswith('job:'):
                        owner = getattr(bridge,'personal',None)
                        if not owner or not owner.verified.is_set() or owner.stopped.is_set():
                            return self.reply(409, {'error':'私人助手尚未核验。'})
                        result = telegram_bridge.private_controls.job_action(owner,body['id'],body['action'])
                    else:
                        result = bridge.recovery.perform(body['id'], body['action'], body.get('confirmed'))
                except telegram_bridge.telegram_api.TelegramError:
                    return self.reply(503, {'error': '话题操作未确认，请刷新查看。'})
                return self.reply(200, result)
            if path == '/api/sessions':
                if body.get('agent') == 'assistant':
                    if not getattr(bridge, 'personal', None) or not bridge.personal.verified.is_set():
                        return self.reply(409, {'error': '私人 Bot 尚未通过身份核验。'})
                    return self.reply(200, {'name': create_private(body.get('nickname'))})
                if body.get('agent') == 'agy' and AGY_WORK:
                    try:
                        name = create_session('agy', body.get('nickname'), project=body.get('project') or str(Path.home().resolve()))
                    except ValueError as exc:
                        return self.reply(400, {'error': str(exc)})
                    return self.reply(200, {'name': name})
                return self.reply(200, {'name': create_session(body.get('agent'), body.get('nickname'))})
            match = re.fullmatch(r'/api/sessions/([^/]+)/(send|key|model|effort|new|kill|rename|agy-login|native|memory|history)', path)
            if not match:
                return self.reply(404, {'error': 'not found'})
            name = match.group(1)
            action = match.group(2)
            # One writer at a time per session: a second phone or tab waits its turn instead of interleaving keys.
            lock = session_lock(name)
            if not lock.acquire(timeout=20):
                return self.reply(409, {'error': '这个会话正在处理另一次操作，请稍后再试'})
            try:
                session = find_session(name)
                target = body.get('voice_session') if isinstance(body.get('voice_session'), dict) else body
                if ((bridge or target.get('run')) and target.get('run') != session.get('run')
                        or bridge and (session.get('candidate') in bridge.recovery.candidates()
                                       or (target.get('binding') or None) != bridge.web_binding(session))):
                    return self.reply(409, {'error': '会话已经变化，请重新打开。'})
                if action in ('memory', 'history'):
                    if (not session.get('private') or not getattr(bridge, 'personal', None)
                            or not bridge.personal.verified.is_set() or not body.get('run')
                            or body.get('run') != session['run'] or body.get('binding') != bridge.web_binding(session)):
                        return self.reply(409, {'error': '请在已核验的私人会话操作。'})
                    try:
                        if action=='memory' and body.get('action')=='accounts':
                            import account_handoff
                            owner = bridge.personal
                            bound = owner.web_topic(session)
                            op = body.get('op','view')
                            if op in ('add','switch','unbind'):
                                return self.reply(200,account_handoff.usage(
                                    owner,session,bound,op,slot=body.get('slot'),confirmed=bool(body.get('confirmed'))))
                            lock.release()
                            try:
                                result = account_handoff.usage(owner,session,bound,op)
                            finally:
                                lock.acquire()
                            live = find_session(name)
                            if (live.get('run')!=session['run'] or not owner.verified.is_set()
                                    or owner is not bridge.personal or bridge.web_binding(live)!=body.get('binding')):
                                return self.reply(409,{'error':'会话已变化，请重新查看额度。'})
                        elif action == 'history':
                            owner = bridge.personal
                            lock.release()
                            try:
                                result = owner.history.query(body, session['dialog'])
                            finally:
                                lock.acquire()
                            live = find_session(name)
                            if (not live.get('private') or live.get('run') != body['run']
                                    or live.get('dialog') != session['dialog'] or owner is not getattr(bridge, 'personal', None)
                                    or not owner.verified.is_set() or bridge.web_binding(live) != body.get('binding')):
                                return self.reply(409, {'error': '私人会话已变化，请重查。'})
                        else:
                            result = private_actions.execute(Path.home(), session, body)
                    except private_actions.Conflict as exc:
                        return self.reply(409, {'error': str(exc)})
                    return self.reply(200, result)
                if action == 'native':
                    if (not body.get('run') or set(body) - {'run', 'binding', 'command', 'confirm'}
                            or body.get('binding') != (bridge.web_binding(session) if bridge else None)):
                        return self.reply(409, {'error': '会话或命令参数已变化。'})
                    result = native_commands.execute(sys.modules[__name__], session, body.get('command'), body.get('confirm'))
                    return self.reply(200, result)
                if action == 'rename':
                    remember(name, nickname=str(body.get('nickname') or '').strip()[:40] or name)
                    return self.reply(200, {})
                if action == 'kill':
                    if body.get('confirm') != name or not body.get('run'):
                        return self.reply(409, {'error': '请刷新并重新确认关闭。'})
                    if bridge:
                        bridge.close_web(session, body.get('binding'))
                    else:
                        close_session(name)
                    return self.reply(200, {})
                if session.get('read_only'):
                    return self.reply(409, {'error': '不是平台工作会话，请在原终端操作。'})
                if action == 'key':
                    key = body.get('key')
                    if key not in KEYS:
                        return self.reply(400, {'error': 'key not allowed'})
                    if session['agent'] == 'agy':
                        if session.get('agy_native'):
                            if key in ('Escape', 'C-c'):
                                state = ask_agy(session, 'status')
                                if key == 'Escape' and (state.get('review') or agy_choice_menu(screen(name))):
                                    result = agy_send_key(session, name, 'Escape')
                                else:
                                    result = ask_agy(session, 'cancel')
                            else:
                                result = agy_send_key(session, name, key)
                            return self.reply(409 if result.get('error') else 200, result)
                        if key not in ('Escape', 'C-c'):
                            return self.reply(400, {'error': 'Antigravity 只支持用 Esc 或 Ctrl+C 取消。'})
                        result = ask_agy(session, 'cancel')
                        return self.reply(409 if result.get('error') else 200, result)
                    if bridge and key in ('Escape', 'C-c'):
                        bridge.recovery.before_input(bridge.web_topic(session), 'cancel')
                    notice = ''
                    if session['agent'] == 'codex' and (key == 'Enter' or key.isdigit()):
                        notice = codex_answer_key_notice(screen(name), key)
                    send_keys(name, key, pause=0)
                    return self.reply(200, {'notice': notice} if notice else {})
                if session['dead']:
                    return self.reply(409, {'error': '这个会话里的程序已退出'})
                # Text goes to whatever holds the pane, a bare shell included (2026-11-14). The slash
                # commands below are only ever typed into an agent.
                if action != 'send' and (session['state'] == 'exited' or not session['agent']):
                    return self.reply(409, {'error': 'Agent 没有在这个会话里运行'})
                if action == 'agy-login':
                    if session['agent'] != 'agy' or session['created'] != body.get('created') or not session['_agent_process']:
                        return self.reply(409, {'error': '请在当前的 Antigravity 会话中登录。'})
                    state = ask_agy(session, 'status')
                    if state.get('error') and not (session.get('agy_native') and state['error'] == agy_session.LOGIN):
                        return self.reply(409, {'error': state['error']})
                    owner = (self.login_id(), name, session['created'], session['_agent_process'][0])
                    try:
                        result = google_login.request(AGENTS['agy']['command'], DATA.resolve() / 'agy' / 'workspace', owner, body)
                        if session.get('agy_native') and result.get('logged_in'):
                            outcome = ask_agy(session, 'logged_in')
                            if outcome.get('error'):
                                return self.reply(409, outcome)
                    except RuntimeError as exc:
                        return self.reply(409, {'error': str(exc)})
                    return self.reply(200, result)
                if action == 'send':
                    return self.reply(*deliver_message(name, body, session))
                if action == 'new':
                    agent = session['agent']
                    on_submit = (lambda: bridge.recovery.before_input(bridge.web_topic(session), 'new')) if bridge else None
                    slash(name, AGENTS[agent]['new'], agent=agent, before_enter=on_submit)
                elif session['agent'] == 'pi':
                    return self.reply(200, handle_pi_picker(name, action, body))
                elif action == 'model':
                    set_model(session, body.get('model'))
                elif action == 'effort':
                    set_effort(session, body.get('effort'))
                return self.reply(200, {})
            finally:
                lock.release()
        except (BrokenPipeError, ConnectionResetError):
            return
        except telegram_bridge.Refused as exc:
            return self.reply(409, {'error': str(exc)})
        except KeyError:
            return self.reply(404, {'error': '会话不存在或已关闭'})
        except (ValueError, json.JSONDecodeError):
            return self.reply(400, {'error': '请求无效'})
        except Exception as exc:
            return self.reply(500, {'error': str(exc)[:300]})

    def push(self, body):
        if not badges or self.direct():
            return self.reply(503, {'error': '主屏幕角标未启用，或当前未使用 HTTPS。'})
        if not isinstance(body, dict):
            raise ValueError
        login = self.login_id()
        try:
            if body.get('action') == 'enable':
                result = badges.enable(login, body.get('subscription'))
            elif body.get('action') == 'disable':
                result = badges.disable(login)
            elif body.get('action') == 'read':
                result = badges.read(login, body)
            else:
                raise ValueError
        except PermissionError:
            return self.reply(401, {'error': '请先登录'})
        except OverflowError:
            return self.reply(409, {'error': '角标设备数已达上限，请在不用的设备上关闭角标。'})
        except (OSError, subprocess.SubprocessError):
            return self.reply(503, {'error': 'Mac 上的角标服务暂不可用，请稍后再试。'})
        return self.reply(200, {'badge': result})

    def login(self, body):
        now = time.time()
        with state_lock:
            if login_failures['until'] > now:
                return self.reply(429, {'error': '尝试次数过多，请 %d 秒后再试' % int(login_failures['until'] - now + 1)})
        if not check_password(str(body.get('password') or '')):
            with state_lock:
                login_failures['count'] += 1
                if login_failures['count'] >= 5:
                    login_failures['until'] = now + min(3600, 60 * 2 ** (login_failures['count'] - 5))
            time.sleep(0.5)
            return self.reply(401, {'error': '密码不正确'})
        with state_lock:
            login_failures.update(count=0, until=0.0)
        return self.logged_in(bool(body.get('remember')))

    def transcribe(self, name=None):
        token = self.token()
        if not login_valid(token):
            return self.reply(401, {'error': '请先登录'})
        if name is not None:
            params = parse_qs(self.path.partition('?')[2])
            agent, created, message_id = (params.get(key, [''])[0] for key in ('agent', 'created', 'id'))
            if (not NAME_RE.fullmatch(name) or agent not in AGENTS or not re.fullmatch(r'[0-9]{1,12}', created)
                    or not re.fullmatch(r'[A-Za-z0-9-]{1,80}', message_id)):
                return self.reply(400, {'error': '录音的目标会话无效。'})
            if agent == 'agy' and params.get('attach'):
                try:
                    native = find_session(name).get('agy_native')
                except KeyError:
                    native = False
                if not native:
                    return self.reply(400, {'error': 'Antigravity 不支持语音附带图片或文件。'})
            # Pictures and files picked for this message, already uploaded: one "图片：/文件：<path>" line each,
            # added after the transcript, as a text send does (2026-12-01).
            attach = params.get('attach', [])
            if not all(re.fullmatch('(图片|文件)：' + re.escape(str(UPLOADS)) + r'/\d{8}/[^/\n]+', line) for line in attach):
                return self.reply(400, {'error': '附件路径无效，语音未发送。'})
            working = (name, message_id)
            with state_lock:
                voice_working[working] = voice_working.get(working, 0) + 1
            try:
                return self.receive_voice(token, name, agent, created, message_id, attach)
            finally:
                with state_lock:
                    voice_working[working] -= 1
                    if not voice_working[working]:
                        del voice_working[working]
        return self.receive_voice(token)

    def receive_voice(self, token, name=None, agent=None, created=None, message_id=None, attach=()):
        config = voice_transcription.configuration(DATA)
        if not config:
            return self.reply(503, {'error': '这台 Mac 未配置本地语音转写。'})
        length = self.headers.get('Content-Length', '')
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1 or not re.fullmatch(r'[0-9]{1,10}', length):
            return self.reply(400, {'error': '录音长度无效，请重新录制。'})
        length = int(length)
        if not length:
            return self.reply(400, {'error': '没有收到录音，请重新录制。'})
        if length > voice_transcription.MAX_BYTES:
            return self.reply(413, {'error': '录音超过 8 MB，请录短一点。'})
        if not voice_lock.acquire(blocking=False):
            return self.reply(429, {'code': 'VOICE_BUSY', 'error': '正在转写另一段录音，请稍后重试。'})
        start = time.monotonic()
        try:
            remaining, data = length, bytearray()
            while remaining:
                left = start + voice_transcription.UPLOAD_TIMEOUT - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    return self.reply(400, {'code': 'VOICE_UPLOAD_INTERRUPTED', 'error': '录音上传中断，请重新录制。'})
                data.extend(chunk)
                remaining -= len(chunk)
            self.connection.settimeout(voice_transcription.UPLOAD_TIMEOUT)
            text = voice_transcription.transcribe(data, config)
            print('voice %.2fs ok' % (time.monotonic() - start), flush=True)
        except TimeoutError:
            return self.reply(408, {'code': 'VOICE_UPLOAD_TIMEOUT', 'error': '录音上传超时，请重新录制。'})
        except voice_transcription.VoiceError as exc:
            print('voice %.2fs %s' % (time.monotonic() - start, exc.code), flush=True)
            return self.reply(exc.status, {'code': exc.code, 'error': str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            # Do not expose paths, audio or transcript through exception messages.
            print('voice %.2fs VOICE_INTERNAL' % (time.monotonic() - start), flush=True)
            return self.reply(503, {'error': '本地转写暂不可用，请稍后重试或直接打字。'})
        finally:
            voice_lock.release()
        if name is None:
            return self.reply(200, {'text': text})
        if agent == 'agy' and agy_login.looks_like_code(text):
            return self.reply(400, {'error': agy_login.PRIVATE})
        text = '\n'.join([text, *attach])
        # The whole audio is on the Mac now. Deliver before writing a response, even if the
        # browser has suspended the page or gone away. Don't hold the session lock while transcribing.
        params = parse_qs(self.path.partition('?')[2])
        message = {'text': text, 'id': message_id, 'voice_session': {
            'agent': agent, 'created': int(created), 'run': params.get('run', [None])[0],
            'binding': params.get('binding', [''])[0]}}
        lock = session_lock(name)
        if not lock.acquire(timeout=20):
            return self.reply(409, {'error': '这个会话正在处理另一项操作，请稍后重试发送语音文字。', 'text': text})
        try:
            if not login_valid(token):
                return self.reply(401, {'error': '请先登录'})
            status, result = deliver_message(name, message)
        except KeyError:
            return self.reply(404, {'error': '原会话不存在或已关闭，语音文字未发送。'})
        except Exception:
            return self.reply(503, {'code': 'VOICE_UNCONFIRMED', 'error': '语音文字未确认发送，请回到原会话查看。'})
        finally:
            lock.release()
        if status != 200 and result.get('code') != 'VOICE_SESSION_CHANGED':
            result['text'] = text  # Retry the send, not the recording or the transcription.
        return self.reply(status, result)

    def upload(self):
        """A file's raw bytes in (its name in ?name=), its saved path out and whether the agent should view it as a
        picture. The body is read only after the login and size checks; a refused one stays unread, so the
        connection is closed rather than reused."""
        length = int(self.headers.get('Content-Length') or 0)
        if not login_valid(self.token()):
            self.close_connection = True
            return self.reply(401, {'error': '请先登录'})
        if length > UPLOAD_LIMIT:
            self.close_connection = True
            return self.reply(413, {'error': '文件超过 %d MB' % (UPLOAD_LIMIT // 1024 // 1024)})
        if not length:
            return self.reply(400, {'error': '文件是空的'})
        data = self.rfile.read(length)
        kind = image_type(data)
        name = parse_qs(self.path.partition('?')[2]).get('name', [''])[0]
        return self.reply(200, {'path': save_upload(data, kind, name), 'image': bool(kind)})

    def logged_in(self, remember_me):
        cookie = COOKIE + '=' + new_login(remember_me) + self.cookie_flags() + ('; Max-Age=%d' % REMEMBER_SECONDS if remember_me else '')
        return self.reply(200, {}, headers=[('Set-Cookie', cookie)])


def main():
    global badges, bridge
    if len(sys.argv) > 1 and sys.argv[1] == 'set-password':
        import getpass
        if not sys.stdin.isatty():
            sys.exit('请在 Mac 自己的终端或 Termius 里运行（这里没有可输入密码的终端）')
        print('输入时屏幕上不会显示任何字符，这是正常的；输完按回车。')
        while True:
            first = getpass.getpass('新密码（至少 %d 位）: ' % MIN_PASSWORD)
            if len(first) < MIN_PASSWORD:
                print('太短了：只有 %d 位，至少要 %d 位。再来一次。' % (len(first), MIN_PASSWORD)); continue
            if first != getpass.getpass('再输入一次: '):
                print('两次输入不一样。再来一次。'); continue
            break
        with state_lock:
            save('auth.json', {'password': hash_password(first), 'logins': {}})
        print('密码已设置，所有已登录设备需重新登录')
        return
    server = ThreadingHTTPServer(('0.0.0.0' if TAILNET else HOST, PORT), Handler)
    server.daemon_threads = True
    try:
        configured = push_badge.Badges(load, save, lambda: load('auth.json', {}).get('logins', {}), push_badge.Transport(DATA))
        if configured.key:
            badges = configured
            threading.Thread(target=badges.watch, args=(completed_replies,), daemon=True).start()
            print('Agent Chat Web Push ready (opt-in)', flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print('Agent Chat Web Push unavailable: ' + type(exc).__name__, flush=True)
    # The Telegram side, when DATA/telegram.json names the user and the keychain has the bot token.
    bridge = telegram_bridge.start(sys.modules[__name__])
    print('agent-chat listening on http://%s:%d%s' % (HOST, PORT, ' and this Mac\'s Tailscale address' if TAILNET else ''), flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
