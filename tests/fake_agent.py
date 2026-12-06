"""A stand-in for the Claude CLI in a tmux pane, for the Telegram bridge tests.

Run as a program named `claude` (a symlink to Python), so Agent Chat's process check takes it for Claude. It
keeps the records Agent Chat reads: its registry entry (FAKE_HOME/.claude/sessions/<pid>.json, with busy/idle)
and a transcript (FAKE_HOME/.claude/projects/fake/<session>.jsonl). Bracketed paste is on, like the real CLIs, so
a multi-line message arrives as one. A message is answered after WORK seconds with "ECHO: <message>", except:
  MENU      shows a pick-one list and waits for 1, 2 or Esc
  LIMIT     answers like Claude out of usage: the input box comes back with "· Esc to cancel" under it
  LIMITMENU Claude's usage-limit menu; 2 picks "wait and continue automatically", which leaves LIMIT's screen
  REPLY:<x> answers with the text in the file named x
  QUIT      exits
"""
import json
import os
import select
import sys
import termios
import time
import tty
import uuid
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ['FAKE_HOME'])
WORK = float(os.environ.get('FAKE_WORK', '1.5'))
SESSION = str(uuid.uuid4())
REGISTRY = HOME / '.claude' / 'sessions' / f'{os.getpid()}.json'
TRANSCRIPT = HOME / '.claude' / 'projects' / 'fake' / f'{SESSION}.jsonl'
STARTED = int(time.time() * 1000)


def stamp():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def status(value):
    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(json.dumps({'pid': os.getpid(), 'sessionId': SESSION, 'kind': 'interactive',
                                    'startedAt': STARTED, 'status': value}))


def record(row):
    TRANSCRIPT.parent.mkdir(parents=True, exist_ok=True)
    with TRANSCRIPT.open('a') as log:
        log.write(json.dumps(row, ensure_ascii=False) + '\n')


def out(text):
    sys.stdout.write(text.replace('\n', '\r\n'))
    sys.stdout.flush()


def prompt(status=''):
    out('\n' + '─' * 40 + '\n❯ \n' + '─' * 40 + '\n' + status + '  ⏵⏵ bypass permissions on\n')


LIMITED = ('  ⚠ Usage limit reached · limit resets Dec 11 at 6pm\n'
           '    Continuing automatically at Dec 11 at 6pm · Esc to cancel · /usage-credits to continue now\n')


def read_key(timeout=None):
    ready, _, _ = select.select([0], [], [], timeout)
    return os.read(0, 1024).decode('utf-8', 'replace') if ready else ''


def menu():
    out('\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n\nEnter to select · Esc to cancel\n')
    while True:
        key = read_key()
        if key[:1] in ('1', '2') or key.startswith('\x1b'):
            out('\x1b[6A\x1b[J')  # the CLIs take the list off the screen once it is answered
            return 'chose ' + key[0] if key[0] != '\x1b' else 'cancelled'


def answer(message):
    record({'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': stamp(),
            'message': {'role': 'user', 'content': message}})
    command = message.strip().splitlines()[-1]  # the first message from Telegram has a hint line above it
    if command == 'QUIT':
        sys.exit(0)
    status('busy')
    if command == 'MENU':
        status('waiting')
        text = 'menu ' + menu()
        status('busy')
    elif command == 'LIMIT':
        text = "You've hit your weekly limit · resets Dec 11 at 6pm"
        record({'type': 'assistant', 'uuid': str(uuid.uuid4()), 'timestamp': stamp(),
                'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': text}]}})
        status('idle')
        out('\n  ⎿  ' + text + '\n')
        prompt(LIMITED)
        return
    elif command == 'LIMITMENU':
        status('waiting')
        out('\nWhat do you want to do?\n❯ 1. Stop and wait for limit to reset\n  2. Wait for limit to reset\n'
            '  3. Upgrade your plan\n  4. Add funds to continue\n\nEnter to confirm · Esc to cancel\n')
        while not read_key().startswith('2'):
            pass
        out('\x1b[8A\x1b[J  ⎿  Claude Code will continue automatically at Dec 11 at 6pm.\n')
        status('idle')
        prompt(LIMITED)
        return
    elif command.startswith('REPLY:'):
        text = Path(command[6:]).read_text()
    else:
        text = 'ECHO: ' + message
    deadline = time.time() + WORK
    while time.time() < deadline:
        out('\r✻ Working… (%ds · esc to interrupt)' % int(WORK - (deadline - time.time())))
        if read_key(0.2).startswith('\x1b'):
            status('idle')
            out('\n⎿ Interrupted\n')
            prompt()
            return
    record({'type': 'assistant', 'uuid': str(uuid.uuid4()), 'timestamp': stamp(),
            'message': {'role': 'assistant', 'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': text}]}})
    status('idle')
    out('\n⏺ ' + text + '\n')
    prompt()


def main():
    status('idle')
    old = termios.tcgetattr(0)
    tty.setcbreak(0)
    try:
        out('\x1b[?2004h')  # bracketed paste
        prompt()
        buffer, pasting = '', False
        while True:
            chunk = read_key()
            while chunk:
                if chunk.startswith('\x1b[200~'):
                    pasting, chunk = True, chunk[6:]
                elif chunk.startswith('\x1b[201~'):
                    pasting, chunk = False, chunk[6:]
                elif chunk[0] in '\r\n' and not pasting:
                    message, buffer = buffer, ''
                    chunk = chunk[1:]
                    if message:
                        out('\n❯ ' + message.replace('\n', '\n  ') + '\n')
                        answer(message)
                else:
                    buffer += '\n' if chunk[0] == '\r' else chunk[0]
                    chunk = chunk[1:]
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, old)


if __name__ == '__main__':
    main()
