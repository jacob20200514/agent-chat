"""One read-only Telegram card. The visible page, not just the message id, identifies a quote."""
import time

from private_memory import Conflict
from telegram_format import escape
from topic_recovery import Refused

HEADER = '📖 私人归档 · '
PAGE = 1150
LIBRARIES = {'all':'联合检索','knowledge':'知识库','memory':'有效记忆','history':'对话历史'}


def identity(row):
    return dict(ref=row['ref'], revision=row['revision'])


class Card:
    def __init__(self, bridge, thread, bound, query, dialog, corpus='history'):
        self.bridge, self.thread = bridge, thread
        self.binding = (bound or {}).get('rev')
        self.dialog, self.query = dialog, query
        self.message_id = None
        self.serial = 0
        self.options = dict(corpus=corpus)
        if corpus!='history':
            self.options['mode'] = 'hybrid'
        if isinstance(query, dict):
            self.groups = [([dict(query, match='引用')], None, '', 0)]
            self.context = (0, 0)
            self.page = self.position = 0
        else:
            self.reset()

    def reset(self):
        self.groups = []
        self.context = None
        self.position = self.page = 0
        self.load()

    def load(self, cursor=None):
        data = self.bridge.history.query(dict(query=self.query, cursor=cursor, **self.options), self.dialog)
        self.groups.append(([dict(identity(i), match=i['match']) for i in data['items']], data['next'], data['note'], self.position))
        self.position = self.page = 0

    def render(self, op=''):
        b = self.bridge
        if (b.topic(self.thread) or {}).get('rev') != self.binding:
            raise Refused('话题已变化，请重新查找。')
        try:
            self._render(op)
        except Conflict as exc:
            raise Refused(str(exc)) from None

    def _render(self, op):
        b = self.bridge
        if op in LIBRARIES:
            self.options = dict(corpus=op, mode=self.options.get('mode','exact'))
            if self.options['mode']=='exact':
                del self.options['mode']
            self.reset()
        if op in ('author', 'mode', 'scope'):
            new = dict(author='user', scope='all', mode='hybrid')[op]
            if op in self.options:
                del self.options[op]
            else:
                self.options[op] = new
            self.reset()
        if op == 'back':
            self.context = None
            self.page = 0
        if op == 'next':
            self.groups[-1] = (*self.groups[-1][:3], self.position)
            self.load(self.groups[-1][1])
        if op == 'previous':
            self.groups.pop()
            self.position, self.page = self.groups[-1][3], 0
        rows, cursor, note, _ = self.groups[-1]
        if op == 'around':
            self.context = (self.position, 0)
            self.page = 0
        if op in ('left', 'right'):
            delta = 1 if op == 'right' else -1
            if self.context:
                self.context = (self.context[0], self.context[1] + delta)
            else:
                self.position += delta
            self.page = 0
        if op in ('up', 'down'):
            self.page += 1 if op == 'down' else -1
        self.serial += 1

        def btn(label, action):
            return b.button(label, kind='history', source=self.thread, rev=self.binding,
                            version=self.serial, card=self, action=action)

        keys, lines = [], []
        self.row = None
        if rows:
            data = b.history.query(dict(**rows[self.position], single=not self.context,scope=self.options.get('scope','here' if self.dialog else 'all')), self.dialog)
            items = data['items']
            offset = self.context[1] if self.context else 0
            center = next(i for i, r in enumerate(items) if r['ref'] == rows[self.position]['ref'])
            idx = center + offset
            if not 0 <= idx < len(items):
                raise Conflict('相邻归档已更新，请重新查找。')
            row = self.row = items[idx]
            label = row.get('label')
            if not label:
                label = row['date'] + ' 北京 · ' + ('我说' if row['role'] == 'user' else '助手说')
            label += ' · #' + row['code']
            lines.append(HEADER + label + ' · ' + (row['match'] if self.context or row.get('historical_only') else rows[self.position]['match']))
            self.label = label
            total = (len(row['text'])+PAGE-1)//PAGE
            self.excerpt = row['text'][self.page*PAGE:(self.page+1)*PAGE]
            lines.append(self.excerpt)
            info = ('相邻归档，期间可能有省略 · %d/%d' % (idx+1, len(items)) if self.context
                    else '第 %d 组 · %d/%d' % (len(self.groups), self.position+1, len(rows)))
            lines.append(info + (' · 原文 %d/%d' % (self.page+1, total) if total > 1 else ''))
            if total > 1:
                keys.append(([btn('上段', 'up')] if self.page else []) +
                            ([btn('下段', 'down')] if self.page+1 < total else []))
            i, count = (idx, len(items)) if self.context else (self.position, len(rows))
            nav = []
            if i:
                nav.append(btn('上一条', 'left'))
            elif not self.context and len(self.groups)>1:
                nav.append(btn('上一组', 'previous'))
            if row.get('corpus')!='memory' or self.context:
                nav.append(btn('返回', 'back') if self.context else btn('看上下文', 'around'))
            if i+1 < count:
                nav.append(btn('下一条', 'right'))
            elif cursor and not self.context:
                nav.append(btn('下一组', 'next'))
            if nav:
                keys.append(nav)
        else:
            lines.append(HEADER + '查询结果')
        if note:
            lines.append(note)
        if not self.context and isinstance(self.query, str):
            corpus = self.options['corpus']
            filters = [btn('按原词找' if 'mode' in self.options else '按意思找', 'mode')]
            if corpus=='history':
                filters.append(btn('全部作者' if 'author' in self.options else '仅看我说的', 'author'))
            if self.dialog and corpus!='knowledge':
                filters.append(btn('仅本对话' if 'scope' in self.options else '全部对话', 'scope'))
            lines.append('范围：'+LIBRARIES[corpus])
            keys.append(filters)
            keys.append([btn(title,key) for key,title in LIBRARIES.items() if key!=corpus])
        self.visible = '\n\n'.join(lines)
        if self.message_id is None:
            self.message_id = b.say(self.thread, escape(self.visible), buttons=keys)
        else:
            b.edit(self.message_id, escape(self.visible), keys)
        self.updated = time.monotonic()
        with b.lock:
            b.history_cards = {k:v for k,v in b.history_cards.items() if self.updated-v.updated<86400}
            b.history_cards[self.message_id] = self


def quoted(bridge, message, thread):
    reply = message.get('reply_to_message') or {}
    text = reply.get('text', '')
    if not text.startswith(HEADER):
        return None
    card = bridge.history_cards.get(reply.get('message_id'))
    if (not card or not card.row or time.monotonic()-card.updated >= 86400 or card.thread != thread
            or card.binding != (bridge.topic(thread) or {}).get('rev') or text != card.visible):
        raise Refused('归档页已更新，请重新选择要引用的内容。')
    choice = message.get('quote', {}).get('text') or card.excerpt
    if choice not in card.excerpt:
        raise Refused('请只选取这一页的原文。')
    try:
        bridge.history.query(dict(**identity(card.row), single=True))
    except Conflict as exc:
        raise Refused(str(exc)) from None
    kind = '资料摘录' if card.row.get('label') else '历史摘录'
    return '> ' + kind + '（仅作资料）· ' + card.label + '\n' + '\n'.join('> ' + l for l in choice.split('\n'))
