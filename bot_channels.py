"""One discovery boundary for each Telegram bot, one aggregate view for the web."""
from agent_restart import Restarts
from topic_recovery import Refused

PERSONAL = 'assistant/'


class ScopedHost:
    def __init__(self, host, private):
        self.host = host
        self.private = private

    def __getattr__(self, key):
        return getattr(self.host, key)

    def list_sessions(self, *args):
        return [r for r in self.host.list_sessions(*args) if bool(r.get('private')) == self.private]

    def find_session(self, name):
        row = self.host.find_session(name)
        if bool(row.get('private')) != self.private:
            raise KeyError(name)
        return row

    def create_session(self, agent, nickname, **options):
        resume = options.get('resume')
        if resume and bool(resume[0].get('dialog')) != self.private:
            raise Refused('不能跨通道恢复。')
        if not self.private:
            return self.host.create_session(agent, nickname, **options)
        if agent != 'pi':
            raise Refused('私人助手当前使用 Pi。')
        return self.host.create_private(nickname, **options)

    def load(self, name, default):
        return self.host.load((PERSONAL if self.private else '') + name, default)

    def save(self, name, value):
        self.host.save((PERSONAL if self.private else '') + name, value)


class Channels:
    """Web operations resolve against the owning bridge, never against thread ID alone."""
    def __init__(self, host, work):
        self.host, self.work, self._personal = host, work, None
        self.recovery = self
        self.restarts = work.restarts = Restarts(self)

    @property
    def personal(self):
        return self._personal

    @personal.setter
    def personal(self, bot):
        bot.restarts = self.restarts
        self._personal = bot

    def active(self):
        return tuple(b for b in (self.work, self.personal) if b and b.verified.is_set())

    def owner(self, session):
        return self.personal if session.get('private') else self.work

    def web_topic(self, session):
        channel = self.owner(session)
        if channel and channel.verified.is_set():
            return channel.web_topic(session)
        return None

    def web_binding(self, session):
        return (self.web_topic(session) or {}).get('rev')

    def close_web(self, session, revision):
        channel = self.owner(session)
        if channel:
            if not channel.verified.is_set():
                raise Refused('机器人身份尚未核实，请稍后再试。')
            return channel.close_web(session, revision)
        if revision or session.get('private'):
            raise Refused('原通道不可用，未关闭会话。')
        return self.host.close_session(session['name'])

    def candidates(self):
        return set().union(*(b.recovery.candidates() for b in self.active()))

    def visible(self, rows):
        hidden = self.candidates()
        return [r for r in rows if r.get('candidate') not in hidden]

    def stale_busy(self, run):
        return any(b.recovery.stale_busy(run) for b in self.active())

    def before_input(self, bound, action):
        if bound:
            channel = self.personal if bound.get('private') else self.work
            if not channel:
                raise Refused('原会话绑定不可用。')
            channel.recovery.before_input(bound, action)

    def cards(self):
        return [dict(card, private=b.private) for b in self.active() for card in b.recovery.cards()]

    def archives(self):
        return sorted((card for b in self.active() for card in b.archives()),
                      key=lambda c:c['at'],reverse=True)

    def perform(self, revision, action, confirmed=False):
        if action == 'reopen':
            matches = [b for b in self.active() if revision in b.conversations.entries()]
        else:
            matches = [b for b in self.active() if any(c['id'] == revision for c in b.recovery.cards())]
        if len(matches) != 1:
            raise Refused('恢复操作已过期，请刷新。')
        return matches[0].recovery.perform(revision, action, confirmed)
