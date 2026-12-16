"""One editable Telegram message per group of private memory proposals."""
from datetime import datetime

from private_memory import Conflict
from private_review import CST
import telegram_api
from telegram_format import escape


def date(seconds):
    return datetime.fromtimestamp(seconds, CST).strftime('%Y-%m-%d %H:%M') if seconds else '长期'


def details(p):
    return f"{p['source']} · 有效期：{date(p['expires'])} · 审核截止 {date(p['deadline'])}（北京）"


def pages(items, shared):
    """Keep old and new text together; Telegram counts text after HTML parsing."""
    result = [[]]
    size = 0
    for number, p in items:
        scope = {'USER': '用户画像', 'MEMORY': '核心记忆', 'SOUL': '人格'}.get(
            p['scope'], p['scope'].replace('topic:', '专题 · ', 1))
        change = f"\n原：{p['before']}\n新：" if p['before'] else '：'
        label = '需澄清（网页修订）· ' if p.get('clarify') else ''
        label += '本话题 · ' if p.get('owner') else '全局 · '
        line = f"{number}. {label}{scope}{change}{p['text'] or '遗忘'}"
        if p.get('quote'):
            line += '\n本人原话：'+p['quote']
        if not shared:
            line += '\n' + details(p)
        cost = len(line.encode('utf-16-le')) // 2 + 2
        if len(result[-1]) == 6 or (result[-1] and size + cost > 3600):
            result.append([])
            size = 0
        result[-1].append((number, p['id'], line))
        size += cost
    return result


class MemoryCard:
    """Buttons share one revision. Keep references, not memory bodies, in the button cache."""
    def __init__(self, pending, *, undo=False):
        self.refs = {p['id']: p['digest'] for p in pending}
        self.changes = {p['id'] for p in pending if p['before']}
        self.blocked = {p['id'] for p in pending if p.get('clarify')}
        self.approved = []
        self.rejected = 0
        self.undo = undo
        self.message_id = None
        self.version = 0

    def summary(self):
        parts = []
        if self.approved:
            change = self.undo or not self.changes.isdisjoint(self.approved)
            verb = '已撤销' if self.undo else '已应用' if change else '已保存'
            parts.append(f'✅ {verb} {len(self.approved)} 条记忆' + ('变更' if change else ''))
        if self.rejected:
            parts.append(f'已拒绝 {self.rejected} 条')
        return ' · '.join(parts)

    def handle(self, memory, dialog, request, bridge, thread, bound, button):
        action = request['action']
        note = ''
        if action in ('approve', 'reject', 'undo'):
            ids = self.approved if action == 'undo' else request['ids']
            try:
                created = memory.decide_many(dialog, action, [(i, self.refs[i]) for i in ids])
            except Conflict as exc:
                note = str(exc) + ' 本次未提交，请核对或发 /memory 刷新。'
            else:
                if action == 'undo':
                    view = memory.preview(dialog)['pending']
                    preview = MemoryCard([p for p in view if p['id'] in created], undo=True)
                    preview.message_id = self.message_id
                    self.version += 1
                    return preview.show(bridge, thread, bound, button, view)
                if action == 'approve':
                    self.approved.extend(ids)
                else:
                    self.rejected += len(ids)
                print(f'AgentsBot: memory {action}={len(ids)}', flush=True)
        pending = memory.preview(dialog)['pending']
        self.show(bridge, thread, bound, button, pending, page=request.get('page', 0),
                  individual=request.get('individual', False), note=note)

    def show(self, bridge, thread, bound, button, pending, *, page=0, individual=False, note=''):
        self.version += 1

        def key(label, action, **fields):
            return button(label, action, card=self, version=self.version, **fields)

        current = {p['id']: p for p in pending}
        items = [(n, current[i]) for n, (i, checksum) in enumerate(self.refs.items(), 1)
                 if i in current and current[i]['digest'] == checksum]
        lines = [note, self.summary()]
        keyboard = []
        if items:
            footers = {details(p) for _, p in items}
            shared = len(footers) == 1
            groups = pages(items, shared)
            page = min(page, len(groups) - 1)
            title = '预览撤销' if self.undo else '记忆'
            lines.append(f'🧠 {title} · 待审核 {len(items)} 条')
            if len(groups) > 1:
                lines.append(f'第 {page+1}/{len(groups)} 页 · 全部操作包含所有页')
            lines.append('\n\n'.join(line for _, _, line in groups[page]))
            if shared:
                lines.append(footers.pop())
            if individual:
                for n, pid, _ in groups[page]:
                    row = [key(f'拒绝 {n}', 'reject', ids=[pid], individual=True, page=page)]
                    if pid not in self.blocked:
                        row.insert(0,key(f'批准 {n}', 'approve', ids=[pid], individual=True, page=page))
                    keyboard.append(row)
                keyboard.append([key('返回汇总', 'browse', page=page)])
            else:
                ids = [p['id'] for _, p in items]
                prefix = '全部' if len(ids) > 1 else ''
                approved = [pid for pid in ids if pid not in self.blocked]
                row = [key(prefix + '拒绝', 'reject', ids=ids)]
                if approved:
                    label = prefix+'批准' if len(approved)==len(ids) else f'批准明确项 {len(approved)} 条'
                    row.insert(0,key(label,'approve',ids=approved))
                keyboard.append(row)
                if prefix:
                    keyboard.append([key('逐条选择', 'browse', individual=True, page=page)])
            if len(groups) > 1:
                keyboard.append([key(label, 'browse', page=index, individual=individual)
                                 for label, index in [('上一页', page-1), ('下一页', page+1)] if 0 <= index < len(groups)])
        elif self.approved and not self.undo and not note:
            keyboard.append([key('预览撤销', 'undo')])
        text = escape('\n\n'.join(filter(None, lines)) or '本批已处理或过期。')
        if self.message_id is None:
            self.message_id = bridge.say(thread, text, buttons=keyboard)
        else:
            try:
                bridge.edit(self.message_id, text, keyboard)
            except telegram_api.TelegramError:
                bridge.notice(thread, (self.summary() or note) + ' 卡片更新失败，请发 /memory 查看最新状态。')
                return
        if items and self.version == 1 and bound is not None:
            offered = set(bound.get('offered', ())) | self.refs.keys()
            bridge.change(bound, offered=[i for i in current if i in offered])
            print(f'AgentsBot: memory card={len(items)}', flush=True)
