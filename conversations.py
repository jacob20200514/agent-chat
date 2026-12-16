"""A closed topic is not the lifetime of the native conversation."""
import json
import subprocess
import time
from functools import lru_cache

import recovery
import reply_status
import telegram_format
from private_memory import clean
from topic_recovery import Refused, revision


@lru_cache(maxsize=256)
def latest(agent, path, ident, inode, size, modified):
    """Only a final answer; never the terminal, an intermediate tool call or a file."""
    if agent == 'codex':
        reply = reply_status.latest_reply(path, agent, modified, size)
        if reply and reply[0]:
            return reply_status.reply_status(f'codex:{ident}', reply)
    if agent == 'pi':
        leaf = None
        for line in reply_status.reverse_lines(path):
            row = json.loads(line)
            if not row.get('id') or leaf is not None and row['id'] != leaf:
                continue
            leaf = row.get('parentId')
            if row.get('type') == 'message':
                msg = row['message']
                if msg.get('role') == 'user':
                    return {}
                if msg.get('role') == 'assistant' and msg.get('stopReason') == 'stop':
                    text = '\n'.join(p['text'] for p in msg['content'] if p.get('type') == 'text')
                    if text.strip():
                        reply = (row['id'], row.get('timestamp'), reply_status.excerpt(text))
                        return reply_status.reply_status(f'pi:{path}', reply)
            if leaf is None:
                break
    return {}


def last_answer(agent, path, anchor):
    stat = path.stat()
    return latest(agent, path, anchor['id'], stat.st_ino, stat.st_size, stat.st_mtime_ns)


def snapshot(t, now):
    # Deliberately no pane identity, old card, continuation intent, pending sends or approval state.
    keys = ('title', 'agent', 'session', 'project', 'anchor', 'private', 'last_reply', 'last_reply_at', 'hinted')
    return dict({k:t[k] for k in keys if k in t}, archived_at=now)


def original_settings(agent, path, anchor):
    """The old journal has no launch options. Read the selected branch, never current global defaults."""
    selected = {}
    leaf = anchor.get('leaf')
    for line in reply_status.reverse_lines(path):
        row = json.loads(line)
        if agent == 'codex':
            if row.get('type') == 'turn_context':
                selected = row['payload']
                break
            if row.get('payload',{}).get('type') == 'task_started':
                break
            continue
        if not leaf or row.get('id') != leaf:
            continue
        leaf = row.get('parentId')
        if row.get('type') == 'thinking_level_change':
            selected.setdefault('effort',row.get('thinkingLevel'))
        if row.get('type') == 'model_change':
            selected.setdefault('model',row.get('modelId'))
            selected.setdefault('model_provider',row.get('provider'))
        msg = row.get('message',{})
        if msg.get('role') == 'assistant' and msg.get('model'):
            selected.setdefault('model',msg['model'])
            selected.setdefault('model_provider',msg.get('provider'))
        if selected.get('model') and selected.get('effort'):
            break
    for key in ('model','effort','model_provider'):
        value = selected.get(key)
        if isinstance(value,str) and (value in recovery.EFFORTS if key=='effort' else recovery.MODEL.fullmatch(value)):
            anchor[key] = value


def legacy(home, private, topics):
    """Pre-archive closes kept only the digest of the last answer. Never match on title or proximity."""
    pending = {(t['agent'], t['last_reply']):t for t in topics if t.get('closed') and t.get('ended') == '已关闭'
               and not t.get('archived') and not t.get('switching') and not t.get('unverified')
               and t.get('last_reply') and t['agent'] in ('pi', 'codex') and bool(t.get('private')) == private}
    matches = {}
    for agent in {a for a, _ in pending}:
        if private:
            if agent != 'pi':
                continue
            paths = (home/'.agentsbot/dialogs').glob('*/sessions/*.jsonl')
        else:
            paths = recovery.journal(home, agent).rglob('*.jsonl')
        for path in paths:
            try:
                anchor = recovery.record(home, agent, path, path.parent.parent.name if private else None)
                if not anchor or anchor['state'] != 'done':
                    continue
                reply = last_answer(agent, path, anchor)
                t = pending.get((agent, reply.get('id')))
                if not t or (private and t.get('project') != anchor['cwd']):
                    continue
                key = t['rev']
                if key in matches:
                    matches[key] = None  # ambiguous history
                    continue
                original_settings(agent, path, anchor)
                matches[key] = snapshot(dict(t, anchor=anchor, last_reply_at=reply.get('at')),
                                        reply.get('at') or t['bound_at'])
            except recovery.READ_ERRORS:
                continue  # incomplete or unrelated native journals are not recovery evidence
    return {key:t for key,t in matches.items() if t}


class Conversations:
    def __init__(self, bridge):
        self.b = bridge
        self.legacy = {}
        self.opening = set()

    def load_legacy(self):
        b = self.b
        records = legacy(b.home, b.private, list(b.state['topics'].values()))
        with b.lock:
            self.legacy = records
        print('conversations: ready=1 private=%d legacy=%d archived=%d' %
              (b.private, len(records), len(b.state.get('archives', {}))), flush=True)

    def entries(self):
        with self.b.lock:
            return {**self.legacy, **self.b.state.get('archives', {})}

    def cards(self):
        result = []
        for key,t in self.entries().items():
            valid = recovery.validate(self.b.home, t['agent'], t['anchor'])
            preview = ''
            if valid and t.get('last_reply') and t['agent'] in ('pi', 'codex'):
                try:
                    reply = last_answer(t['agent'], *valid)
                    text = reply.get('excerpt')
                    if reply.get('id') == t['last_reply'] and clean(text):
                        preview = text[:80]
                except recovery.READ_ERRORS:
                    valid = None
            result.append(dict(id=key, title=t['title'], at=t.get('last_reply_at') or t['archived_at'],
                               preview=preview, available=bool(valid), private=self.b.private))
        return sorted(result, key=lambda r:r['at'], reverse=True)

    def close(self, t, fields):
        """Called under the binding lock. The archive and the closed tombstone must commit together."""
        b = self.b
        record = t.get('anchor')
        fields['archived'] = True  # not a pre-archive close, including empty conversations
        if not record or t.get('switching') or t.get('unverified'):
            return b.change(t, **fields)
        key = revision()
        archives = b.state.setdefault('archives', {})
        archives[key] = snapshot(t, b.now_ms())
        try:
            b.change(t, **fields)
        except Refused:
            archives.pop(key)
            raise
        print('conversations: archived=1 agent='+t['agent'], flush=True)

    def close_unbound(self, session):
        """The web can close a new agent before the first Telegram adoption poll."""
        b = self.b
        name, agent = session['name'], session.get('agent')
        if agent not in recovery.HISTORY or not session.get('_agent_process'):
            return b.host.close_session(name)
        anchor = recovery.capture(b.host, b.home, session, b.host.screen(name))
        record = dict(session=name, agent=agent, title=session['agent_label']+' · '+session['nickname'],
                      private=b.private, project=session.get('project'), anchor=anchor)
        with b.lock:
            if b.stopped.is_set() or b.web_topic(session) or b.host.find_session(name)['run'] != session['run']:
                raise Refused('绑定已经变化，请重新确认关闭。')
            archives = b.state.setdefault('archives', {})
            key = revision()
            if anchor:
                archives[key] = snapshot(record,b.now_ms())
                try:
                    b.persist()
                except OSError:
                    archives.pop(key)
                    raise Refused('无法保存归档，未关闭。') from None
            try:
                b.host.close_session(name)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                if anchor and any(s['run']==session['run'] for s in b.host.list_sessions(name)):
                    archives.pop(key)
                    b.persist()
                raise

    def reopen(self, key):
        b = self.b
        with b.lock:
            t = self.entries().get(key)
            if not t or key in self.opening or b.stopped.is_set():
                raise Refused('这段对话已打开或已变化，请刷新列表。')
            if not recovery.validate(b.home, t['agent'], t['anchor']):
                raise Refused('找不到原历史或原工作目录，归档已保留。')
            if any(not item.get('closed') and (item.get('anchor') or {}).get('id') == t['anchor']['id']
                   for item in b.state['topics'].values()):
                raise Refused('原对话已在其他话题打开。')
            taken = {item['title'] for item in b.state['topics'].values() if not item.get('closed')} | b.creating_titles
            title = t['title']
            index = 1
            while title in taken:
                index += 1
                title = t['title'][:115] + f'（{index}）'
            self.opening.add(key)
            b.creating_titles.add(title)
        try:
            thread = b.create_topic(title)
            with b.lock:
                if b.stopped.is_set() or b.topic(thread):
                    raise Refused('新话题未能绑定，归档仍在。')
                # Once the new topic exists, it owns recovery even if the native launcher fails.
                topic = dict(t, title=title, rev=revision(), phase='offline', created=None, bound_at=b.now_ms(),
                             disconnected_at=b.now_ms(), hinted=t.get('hinted', False))
                old = next((x for x in b.state['topics'].values() if x['rev']==key), None)
                pool = self.legacy if key in self.legacy else b.state['archives']
                pool.pop(key)
                if old:
                    old['archived'] = True
                b.state['topics'][str(thread)] = topic
                try:
                    b.persist()
                except OSError:
                    if old:
                        old.pop('archived')
                    pool[key] = t
                    del b.state['topics'][str(thread)]
                    raise Refused('新话题未能保存，原归档仍在。') from None
            result = b.recovery.perform(topic['rev'], 'resume')
            b.notice(thread, '已接回原对话，可以继续聊。')
            return result
        finally:
            with b.lock:
                self.opening.discard(key)
                b.creating_titles.discard(title)

    def show(self, thread, into, query='', page=0, message_id=None):
        b = self.b
        sessions = b.recovery.visible(b.host.list_sessions())
        with b.lock:
            topics = [(int(k),t.copy()) for k,t in b.state['topics'].items() if not t.get('closed')]
        active = {(t['session'],t.get('created')):(k,t) for k,t in topics if t['phase']=='active'}
        items = []
        for s in sessions:
            if not s['agent'] or s['dead'] or s['state']=='exited':
                continue
            k,t = active.get((s['name'],s['created']), (None,None))
            title = s['agent_label']+' · '+s['nickname']
            if t and b.matches(t,s):
                button = dict(kind='conversation', target=k, stamp=t['rev'], action='locate', source=thread)
                label = '进入：'+t['title']
                title += '（已在话题「'+t['title']+'」）'
            else:
                button = dict(kind='bind', session=s['name'],created=s['created'],run=s['run'],topic=into)
                label = ('在这个话题打开：' if into else '在 TG 打开：')+title
            items.append(('🟢', title, label, button, ''))
        for k,t in topics:
            if t['phase'] not in ('offline','restoring'):
                continue
            card = b.recovery.card(t)
            ok = 'resume' in card['actions']
            button = dict(kind='conversation',target=k,stamp=t['rev'],action='resume' if ok else 'options',source=thread)
            items.append(('🟡 待恢复',t['title'],('恢复：' if ok else '查看：')+t['title'],button,''))
        for c in self.cards():
            stamp = time.strftime('%Y-%m-%d %H:%M',time.gmtime(c['at']/1000+8*3600))
            detail = stamp + (' · '+c['preview'] if c['preview'] else '')
            button = dict(kind='conversation', stamp=c['id'], action='reopen', source=thread) if c['available'] else None
            items.append(('⚪ 已归档',c['title'],'重新打开：'+c['title'],button,
                          detail if button else stamp+' · 未找到原历史'))
        matches = [item for item in items if query.casefold() in item[1].casefold()]
        pages = max(1,(len(matches)+5)//6)
        page = min(page,pages-1)
        lines = [f'<b>我的对话</b> · {len(matches)} 条 · {page+1}/{pages}', '正在运行的会话、待恢复与归档 · /sessions 名称']
        rows = []
        for index,(state,title,label,button,detail) in enumerate(matches[page*6:page*6+6],1):
            lines.append(f'{index}. {state} '+telegram_format.escape(title[:115]))
            if detail:
                lines.append(telegram_format.escape(detail))
            if button:
                suffix = f' · {index}' if state.startswith('⚪') else ''
                rows.append([b.button(label[:46]+suffix, **button)])
        nav = [b.button(label,kind='conversations',source=thread,into=into,query=query,page=n)
               for label,n in [('上一页',page-1),('下一页',page+1)] if 0 <= n < pages]
        if nav:
            rows.append(nav)
        if not matches:
            lines.append('没有匹配的对话。' if query else '还没有对话。发 /new 新建。')
        if message_id:
            return b.edit(message_id,'\n'.join(lines),rows)
        return b.say(thread,'\n'.join(lines),buttons=rows)

    def select(self, payload):
        b = self.b
        if payload['action']=='reopen':
            return self.reopen(payload['stamp'])
        target = payload['target']
        t = b.topic(target)
        if not t or t['rev'] != payload['stamp'] or t.get('closed'):
            raise Refused('对话状态已变化，请重新发 /sessions。')
        if payload['action']=='options':
            return b.recovery.show(target,t,force=True)
        if payload['action']=='resume':
            b.recovery.perform(t['rev'],'resume')
        b.current(t)
        b.notice(target,'已定位到这个话题，可以继续聊。')
