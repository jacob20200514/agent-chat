"""Small, parameterless, verified TUI operations. Both callers hold the host session lock."""
import json
import re
import secrets
import time
from pathlib import Path

import recovery
from topic_recovery import Refused

COMMANDS = {'codex': ('compact',), 'pi': ('session', 'compact')}
CONFIRM = '压缩会用摘要替代部分上下文，可能消耗模型额度。确认压缩当前会话？'
UNCONFIRMED = '压缩已提交，还没有核实完成。请查看会话，不要重复提交。'
STATS = re.compile(r'(?m)^\s*Messages\s+Total: (\d+)\s+User: (\d+)\s+Assistant: (\d+)\s+'
                   r'Tools: (\d+) calls, (\d+) results\s+Tokens\s+Input: ([\d,]+)')
tickets = {}  # latest per pane, invalid after restart; consumed before any keystroke


def direct(message, command, username, *, arguments=False):
    if any(k in message for k in ('forward_sender_name', 'forward_signature', 'forward_origin', 'forward_date', 'forward_from', 'forward_from_chat',
                                 'sender_chat', 'via_bot', 'quote', 'external_reply', 'voice', 'document',
                                 'caption', 'photo', 'is_automatic_forward')):
        return False
    # Telegram may attach the forum creation service message even on a direct post.
    reply = message.get('reply_to_message')
    if reply is not None and 'forum_topic_created' not in reply and not (
            reply.get('message_id') == message.get('message_thread_id') and reply.get('message_id')
            and not reply.get('text') and not reply.get('caption')):
        return False
    text = message.get('text')
    if arguments and isinstance(text, str) and text.split():
        text = text.split()[0]
    return text == '/' + command or bool(username and text == '/' + command + '@' + username)


def identity(host, session, *, typing=False):
    agent, name = session['agent'], session['name']
    row = host.find_session(name)
    if not row.get('_agent_process') or row['dead'] or row['agent'] != agent or row['run'] != session['run']:
        raise Refused('会话已变化，请重新打开。')
    raw = host.screen(name)
    if not typing and not recovery.ready(host, agent, raw):
        raise Refused('请等本轮结束、退出菜单并清空草稿后再试。')
    item = recovery.capture(host, Path.home(), row, raw)
    if not item or item['state'] not in ('done', 'cancelled'):
        raise Refused('无法确认原对话已空闲。请先完成一轮对话。')
    if agent == 'pi':
        _, ident, _, leaf, busy = recovery.pi_identity(host, name)
        if busy == 'busy' or (ident and ident != item['id']) or (leaf and leaf != item['leaf'] and not typing):
            raise Refused('Pi 尚未空闲或已经切换分支。')
    return tuple(item.get(k) for k in ('id', 'inode', 'turn', 'leaf', 'path', 'size'))


def completion(agent, path, offset):
    with path.open('rb') as stream:
        stream.seek(offset)
        for line in stream:
            if not line.endswith(b'\n'):
                break
            row = json.loads(line)
            if agent == 'pi' and row.get('type') == 'compaction':
                return True
            if agent == 'codex' and row.get('type') == 'compacted':
                return True
    return False


def execute(host, session, command, confirmation=None):
    agent, name = session['agent'], session['name']
    if not isinstance(command, str) or command not in COMMANDS.get(agent, ()):
        raise Refused('当前 Agent 不支持这个命令。')
    proof = identity(host, session)
    if command == 'compact':
        if confirmation is None:
            token = secrets.token_hex(12)
            tickets[name] = (token, session['run'], proof, time.monotonic() + 90)
            return {'confirm': token, 'notice': CONFIRM}
        ticket = tickets.get(name)
        if (not ticket or ticket[:3] != (confirmation, session['run'], proof) or ticket[3] < time.monotonic()):
            raise Refused('确认已过期或对话已变化，请重新发起。')
        del tickets[name]
    elif confirmation is not None:
        raise Refused('该命令不接受参数。')

    def check():
        if identity(host, session, typing=True) != proof:
            raise Refused('原对话已变化，未按回车。')

    before = host.capture(name)
    host.slash(name, '/' + command, agent=agent, before_enter=check)
    path = recovery.journal(Path.home(), agent, session.get('dialog')) / proof[-2]
    deadline = time.monotonic() + (3 if command == 'session' else 8)
    while time.monotonic() < deadline:
        time.sleep(.2)
        current = host.find_session(name)
        if current['run'] != session['run'] or current['agent'] != agent or not current.get('_agent_process'):
            break
        if command == 'session':
            after = host.capture(name)
            report = after.rpartition('Session Info')[2]
            if after.count('Session Info') > before.count('Session Info') and 'ID: ' + proof[0] in report:
                stats = STATS.search(report)
                if stats:
                    print('native: session=1 agent=pi', flush=True)
                    return {'notice': '共 %s 条消息 · 用户 %s · 助手 %s · 工具调用 %s 次，返回 %s 次 · 输入 %s tokens' % stats.groups()}
        else:
            if path.stat().st_ino != proof[1]:
                break
            if completion(agent, path, proof[-1]):
                print('native: compact=1 agent=%s' % agent, flush=True)
                return {'notice': '已核实上下文压缩完成。'}
            if agent == 'pi' and host.capture(name).count('Compaction failed:') > before.count('Compaction failed:'):
                raise Refused('Pi 压缩失败，请检查会话是否太短或模型不可用。')
    print('native: %s=0 agent=%s unconfirmed' % (command, agent), flush=True)
    raise Refused(UNCONFIRMED if command == 'compact' else '未能核实新的会话统计，请查看终端。')
