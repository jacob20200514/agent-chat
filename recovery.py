"""Local proof of identity and turn state. No prompts, tool arguments or transcript text in the journal."""
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
from functools import lru_cache
from pathlib import Path

import agy_session
import agy_turns
import private_pi
import reply_status

CONTINUE = ('上一轮意外中断。先只读核对已有对话、工具结果、当前文件和任务状态，告诉我已完成什么。'
            '已经完成就直接报告；只继续确定未完成且仍在原授权范围内的部分。不要重放原请求，'
            '不要重复写入、执行命令或对外操作。结果不确定先核实，无法核实就停下问我。'
            '需要单独确认的操作仍要重新确认。')
HISTORY = {'codex': '.codex/sessions', 'pi': '.pi/agent/sessions', 'agy': '.gemini/antigravity-cli/conversations'}
ID = re.compile(r'[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}', re.I)
MODEL = re.compile(r'[\w][\w./:-]{0,150}')
EFFORTS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')
READ_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, subprocess.SubprocessError)


def codex_turn(path, signal=None):
    """Inspect just the most recent root turn. A tool without a result may still be taking effect."""
    results = set()
    user = unsafe = False
    model = effort = rejected = None
    for line in reply_status.reverse_lines(path):
        row = json.loads(line)
        event = row.get('payload', {})
        kind = event.get('type')
        if row.get('type') == 'turn_context':
            model, effort = event.get('model'), event.get('effort')
        if row.get('type') == 'response_item':
            if kind in ('function_call_output', 'custom_tool_call_output'):
                results.add(event.get('call_id'))
                if re.search(r'process running with session|background task', str(event.get('output', '')), re.I):
                    unsafe = True
            elif kind in ('function_call', 'custom_tool_call'):
                if not event.get('call_id') or event['call_id'] not in results:
                    unsafe = True
        if row.get('type') != 'event_msg':
            continue
        if kind == 'user_message' or (kind == 'item_completed' and event.get('item', {}).get('type') == 'UserMessage'):
            user = True
        if kind not in ('task_started', 'task_complete', 'turn_aborted'):
            continue
        turn = event.get('turn_id')
        if not turn or event.get('root_turn_id', turn) != turn:
            continue
        if rejected:
            if kind != 'task_started' or turn != rejected or unsafe or not user:
                return rejected, 'unknown', model, effort
            return turn, 'error', model, effort
        if kind != 'task_started':
            error = event.get('error')
            if (kind=='task_complete' and not event.get('last_agent_message') and isinstance(error,dict)
                    and error.get('codex_error_info')=='usage_limit_exceeded'):
                # This is a terminal rejection, not a successful task_complete. Check earlier tools too.
                rejected = turn
                if signal is not None:
                    signal['quota_at'] = reply_status.millis(row.get('timestamp'))
                continue
            return turn, 'done' if kind == 'task_complete' else 'cancelled', model, effort
        return turn, 'open' if user and not unsafe else 'unknown', model, effort
    return None, 'unknown', model, effort


def pi_turn(path, signal=None):
    """Follow the current branch only. An explicit abort is never an unexpected interruption."""
    leaf = None
    results = set()
    unsafe = False
    state = None
    for line in reply_status.reverse_lines(path):
        row = json.loads(line)
        if row.get('type') == 'session':
            break
        if not row.get('id') or leaf is not None and leaf != row['id']:
            continue
        leaf = row.get('parentId')
        if row.get('type') == 'message':
            msg = row['message']
            if msg.get('role') == 'user':
                return row['id'], 'unknown' if unsafe else state or 'open', None, None
            if msg.get('role') == 'toolResult':
                results.add(msg.get('toolCallId'))
            if msg.get('role') == 'assistant':
                reason = msg.get('stopReason')
                if reason in ('stop', 'aborted', 'error', 'length'):
                    if (not state and reason=='error' and signal is not None and msg.get('provider')=='openai-codex'
                            and re.search(r"^(?:Codex error: )?(?:The usage limit has been reached|You have hit your ChatGPT usage limit|usage_limit_reached)\b",
                                          msg.get('errorMessage') or '',re.I)):
                        signal.update(quota_at=reply_status.millis(row.get('timestamp')),quota_model=msg.get('model'))
                        if re.fullmatch('[AB]:[1-9][0-9]*',str(msg.get('agentsbotAccount',''))):
                            signal['quota_account'] = msg['agentsbotAccount']
                    state = state or {'stop': 'done', 'aborted': 'cancelled', 'error': 'error', 'length': 'error'}[reason]
                for item in msg.get('content', []):
                    if isinstance(item, dict) and item.get('type') == 'toolCall' and item.get('id') not in results:
                        unsafe = True
        if leaf is None:
            break
    return None, 'unknown', None, None


@lru_cache(maxsize=48)
def inspect_file(agent, path, inode, size, modified):
    with path.open('rb') as f:
        header = json.loads(f.readline(1024 * 1024))
        f.seek(-1, os.SEEK_END)
        if f.read(1) != b'\n':
            return None
    if agent == 'codex':
        if header.get('type') != 'session_meta':
            return None
        header = header['payload']
        if not (header.get('source') == 'cli' or
                header.get('source') == 'vscode' and header.get('originator') == 'codex-tui'):
            return None
    elif header.get('type') != 'session':
        return None
    ident = header['id']
    if not ID.fullmatch(ident) or not path.name.endswith(ident + '.jsonl'):
        return None
    last = json.loads(next(reply_status.reverse_lines(path), b'{}'))
    signal = {}
    turn, state, model, effort = (codex_turn if agent == 'codex' else pi_turn)(path, signal)
    if not turn or agent == 'pi' and not last.get('id'):
        return None
    info = path.lstat()
    if (inode, size, modified) != (info.st_ino, info.st_size, info.st_mtime_ns):
        return None
    return dict(id=ident, cwd=header['cwd'], inode=inode, turn=turn, state=state, size=size,
                leaf=last.get('id') if agent == 'pi' else None, model=model, effort=effort,
                **(signal if state=='error' else {}))


def journal(home, agent, dialog=None, account=None):
    if dialog is None:
        if agent == 'codex' and isinstance(account, str) and account.startswith('B:') and account[2:].isdigit():
            return home / '.agentsbot/accounts' / ('B-' + account[2:]) / 'sessions'
        return home / HISTORY[agent]
    if agent != 'pi':
        raise ValueError('private journal needs pi')
    return private_pi.folder(home, dialog) / 'sessions'


PI_META_NODES = frozenset({'thinking_level_change', 'model_change', 'session_info', 'custom'})


def pi_leaf_matches(path, reported_leaf, file_leaf):
    """Allow Pi metadata entries (e.g. /effort or /model changes) appended after the last turn's leaf.

    `pi-session-status.ts` updates `@agent-chat-pi-leaf` on session_start/agent_end/compact, not on
    idle thinking_level_change. Walking back only through metadata parent links preserves branch
    integrity while letting idle Pi sessions upgrade cleanly after /effort or /model.
    """
    if not reported_leaf or reported_leaf == file_leaf:
        return True
    if not file_leaf:
        return False
    current = file_leaf
    steps = 0
    try:
        for line in reply_status.reverse_lines(path):
            row = json.loads(line)
            if row.get('id') != current:
                continue
            if row.get('type') not in PI_META_NODES:
                return False
            current = row.get('parentId')
            steps += 1
            if current == reported_leaf:
                return True
            if not current or steps >= 16:
                return False
    except READ_ERRORS:
        return False
    return False


def record(home, agent, path, dialog=None, account=None):
    root = journal(home, agent, dialog, account)
    if not path.is_absolute() or path.resolve() != path or not path.is_relative_to(root):
        return None
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_uid != os.getuid():
        return None
    item = inspect_file(agent, path, info.st_ino, info.st_size, info.st_mtime_ns)
    if item:
        if dialog is not None:
            if path.parent != root or info.st_nlink != 1 or item['cwd'] != str(root.parent / 'project'):
                return None
            item['dialog'] = dialog
        if agent == 'codex' and isinstance(account, str) and account.startswith('B:') and account[2:].isdigit():
            item['codex_account'] = account
        cwd = Path(item['cwd'])
        if cwd.is_dir() and cwd.resolve() == cwd and cwd.is_relative_to(home):
            return dict(item, path=str(path.relative_to(root)), directory=cwd.stat().st_ino)
    return None


def pi_identity(host, name):
    fields = host.tmux('display-message', '-p', '-t', host.target(name),
                       '#{@agent-chat-pi-session}\t#{@agent-chat-pi-id}\t#{@agent-chat-pi-cwd}\t'
                       '#{@agent-chat-pi-leaf}\t#{@agent-chat-pi-busy}').rstrip('\n').split('\t')
    if len(fields) != 5:
        raise ValueError('invalid pane identity')
    return fields


def capture(host, home, session, raw, *, restored=False):
    """Return a verified internal snapshot. Never substitute a neighbouring history."""
    agent = session['agent']
    if agent not in HISTORY or not session.get('_agent_process'):
        return None
    try:
        if agent == 'agy':
            state = host.ask_agy(session, 'identity')
            path = agy_session.history(home, state.get('id'))
            if not path or not state.get('owner') or not state.get('scope'):
                return None
            native = bool(session.get('agy_native'))
            if native != bool(state.get('native')):
                return None
            folder = Path(state['cwd']) if native else host.DATA.resolve() / 'agy/workspace'
            if native and str(folder) != session.get('project'):
                return None
            info = path.stat()
            extra = {}
            if native:
                log, _, stamps = agy_turns.records(home, state['id'])
                if not log.stat().st_size or stamps != state.get('records'):
                    return None
                extra = dict(native=True, device=folder.stat().st_dev, records=stamps, log_size=log.stat().st_size)
            turn = None
            state_val = 'unknown' if state['working'] else 'done'
            quota_info = {}
            if not state['working']:
                err = agy_turns.terminal_error(path, state['id'])
                if err:
                    if err.get('error_note'):
                        quota_info['error_note'] = err['error_note']
                    if err.get('continuable'):
                        turn = err['turn']
                        state_val = 'error'
                        if err.get('quota'):
                            quota_info.update({k: err[k] for k in ('quota_at', 'quota_model', 'quota_reset') if err.get(k) is not None})
                    else:
                        state_val = 'unknown'
            return dict(id=state['id'], path=path.name, owner=state['owner'], scope=state['scope'],
                        **extra, **quota_info,
                        cwd=str(folder), directory=folder.stat().st_ino, inode=info.st_ino, size=info.st_size,
                        turn=turn, state=state_val,
                        model=state.get('model'), effort=state.get('effort'))
        if agent == 'pi':
            filename, ident, cwd, leaf, activity = pi_identity(host, session['name'])
            item = record(home, agent, Path(filename), session.get('dialog'))
            if not item or (ident and ident != item['id']) or (cwd and cwd != item['cwd']):
                return None
            # Older extensions can bookmark a known file. New candidates must attest the ID and branch.
            if restored and (not ident or not cwd or not leaf or leaf != item['leaf'] or activity != 'idle'):
                return None
            if activity == 'busy' and item['state'] == 'open':
                item['observed_busy'] = True
        else:
            account = session.get('account')
            codex_root = (home / '.agentsbot/accounts' / ('B-' + account[2:])
                          if isinstance(account, str) and account.startswith('B:') and account[2:].isdigit()
                          else home / '.codex')
            ident, path = reply_status.bound_codex_transcript(codex_root, *session['_agent_process'])
            item = record(home, agent, path, account=account) if path else None
            if not item or ident != item['id']:
                return None
        status = session.copy()
        host.update_agent_status(status, host.clean(raw))
        if agent == 'pi':
            status['model_provider'] = host.pi_pane_settings(session['name'])[0]
        for field in ('model', 'effort', 'model_provider'):
            value = status.get(field) or item.get(field)
            if value and value not in ('unknown', 'no-model') and (value in EFFORTS if field == 'effort' else MODEL.fullmatch(value)):
                item[field] = value
            else:
                item.pop(field, None)
        return item
    except READ_ERRORS:
        return None


def validate(home, agent, anchor):
    """Only an existing transcript in its original directory can be reopened."""
    if agent not in HISTORY or not anchor:
        return None
    try:
        if agent == 'agy':
            path = agy_session.history(home, anchor['id'])
            folder = Path(anchor['cwd'])
            if (not path or path.name != anchor['path'] or path.stat().st_ino != anchor['inode']
                    or folder.resolve() != folder or folder.stat().st_ino != anchor['directory']
                    or (anchor.get('native') and folder.stat().st_dev != anchor.get('device'))
                    or not anchor.get('owner') or not anchor.get('scope')):
                return None
            if anchor.get('native'):
                log, _, stamps = agy_turns.records(home, anchor['id'])
                if stamps != anchor.get('records') or log.stat().st_size < anchor['log_size']:
                    return None
            return path, anchor
        path = journal(home, agent, anchor.get('dialog'), anchor.get('codex_account')) / anchor['path']
        item = record(home, agent, path, anchor.get('dialog'), anchor.get('codex_account'))
        if not item or any(item[k] != anchor[k] for k in ('id', 'path', 'inode', 'cwd', 'directory')):
            return None
        if item['size'] < anchor['size']:
            return None
        if agent == 'pi' and item['leaf'] != anchor['leaf']:
            # A final reply may land between the last poll and the crash. Accept only direct descendants.
            parent = anchor['leaf']
            with path.open('rb') as f:
                f.seek(anchor['size'])
                for line in f:
                    entry = json.loads(line)
                    if entry.get('parentId') != parent or not entry.get('id'):
                        return None
                    parent = entry['id']
            if parent != item['leaf']:
                return None
        return path, item
    except READ_ERRORS:
        return None


def resume_command(command, agent, anchor, path):
    # Use the configured launcher, not a reconstructed terminal command. Remove only new-session defaults.
    command = re.sub(r' (?:--(?:model|provider|thinking) |--(?:model|provider|thinking)=)[\w./:-]+(?= |$)', '', command)
    command = re.sub(r' -c model_reasoning_effort=[a-z]+(?= |$)', '', command)
    args = []
    if anchor.get('model'):
        args.extend(['--model', anchor['model']])
    effort = anchor.get('effort')
    if agent == 'pi':
        if anchor.get('model_provider') and anchor.get('model'):
            args.extend(['--provider', anchor['model_provider']])
        if effort:
            args.extend(['--thinking', effort])
        args.extend(['--session', str(path)])
    else:
        if effort:
            args.extend(['-c', 'model_reasoning_effort=' + effort])
        args.extend(['resume', anchor['id']])
    return command + ' ' + shlex.join(args)


def can_continue(bound, current):
    old = bound.get('anchor') or {}
    return bool(current and current.get('turn') and current['turn'] == old.get('turn')
                and current['id'] == old.get('id') and current['size'] == old.get('size')
                and current['state'] in ('open', 'error') and old.get('state') == current['state']
                and (bound['agent'] != 'pi' or current['state'] == 'error' or old.get('observed_busy'))
                and bound.get('interrupted') == current['turn']
                and current['turn'] not in (bound.get('cancelled'), bound.get('consumed'))
                and not bound.get('switching'))


def ready(host, agent, raw):
    if host.busy(raw, agent) or host.choice_menu(raw):
        return False
    if agent == 'pi':
        return host.pi_editor_text(raw) == '' and not host.pi_picker(raw)
    if agent == 'codex':
        if host.codex_usage_view(raw) or host.codex_warnings_view(raw):
            return False
        # Codex 0.177 shows the empty editor before it has loaded the conversation or model.
        footer = [line.strip() for line in raw.rstrip().splitlines()[-5:]]
        return 'Resuming session…' not in footer and any(
            re.fullmatch(r'›(?: Ask Codex to do anything)?', line) for line in footer)
    return not any(prompt in raw for prompt in host.TRUST_PROMPTS)
