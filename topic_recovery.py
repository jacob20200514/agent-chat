"""One topic's durable binding is authoritative for both the web UI and Telegram."""
import secrets
import subprocess
import time
from pathlib import Path

import model_catalogs
import quota_resume
import account_handoff as handoff
import private_accounts as accounts
from private_memory import Conflict
import recovery
import telegram_api
import telegram_format


class Refused(Exception):
    """A user-facing reason an action was not done."""


def revision():
    return secrets.token_hex(12)


class Recovery:
    def __init__(self, bridge):
        self.b = bridge
        self.host = bridge.host
        self.presented = set()

    def candidates(self):
        with self.b.lock:
            return {t['operation'] for t in self.b.state['topics'].values() if t.get('operation')}

    def visible(self, rows):
        hidden = self.candidates()
        return [s for s in rows if s.get('candidate') not in hidden]

    def before_input(self, bound, action):
        if not bound or bound['agent'] not in recovery.HISTORY:
            return
        if bound.get('run'):
            self.b.last_input[bound['run']] = time.time_ns()
        anchor = bound.get('anchor') or {}
        if action == 'new':
            self.b.change(bound, switching=anchor.get('id') or True, anchor=None, interrupted=None,
                          rev=revision(), cancelled=None, sending=None, quota=None)
        elif action == 'cancel':
            self.b.change(bound, cancelled=anchor.get('turn'), interrupted=None, quota=None)
        elif bound.get('interrupted'):
            self.b.change(bound, interrupted=None, consumed=bound['interrupted'],quota=None)

    def track(self, bound, seen, rev):
        if bound['agent'] not in recovery.HISTORY or not seen or 'raw' not in seen:
            return
        item = recovery.capture(self.host, self.b.home, seen['session'], seen['raw'])
        if not item and bound.get('anchor') and bound['agent'] != 'agy':
            # A pane can disappear between reading its screen and querying its native identity.
            # Only a still-live matching process can invalidate the last verified identity.
            rows = self.host.list_sessions(bound['session'])
            if not any(self.b.matches(bound,s) and s.get('_agent_process') and not s['dead'] for s in rows):
                return
        with self.b.lock:
            if bound['phase'] != 'active' or rev != bound['rev']:
                return
            old = bound.get('anchor') or {}
            if not item:
                if bound['agent'] == 'agy':
                    return  # transient private socket failure isn't a change of cascade
                if old and not bound.get('unverified'):
                    self.b.change(bound, unverified=True)
                return
            if bound.get('switching') == item['id']:
                return
            same = item['id'] == old.get('id')
            if same:
                for field in ('model', 'model_provider', 'effort'):
                    if field not in item and old.get(field):
                        item[field] = old[field]
            if item['state'] == 'open' and bound['agent'] == 'pi':
                item['observed_busy'] = bool(item.get('observed_busy') or seen['working']
                                             or same and old.get('turn') == item['turn'] and old.get('observed_busy'))
            if item == old and not bound.get('unverified') and not (
                    item['state'] == 'error' and not seen['working'] and not bound.get('interrupted')
                    and item['turn'] not in (bound.get('cancelled'), bound.get('consumed'))):
                return
            fields = dict(anchor=item, switching=None, unverified=False)
            if old and not same:
                fields.update(rev=revision(), interrupted=None, cancelled=None, consumed=None,
                              last_reply=(seen.get('reply') or {}).get('id'), hinted=False)
            if not same or old.get('turn') != item['turn'] or item['state'] not in ('open', 'error'):
                fields.update(interrupted=None, sending=None)
            if (item['state'] == 'error' and not seen['working']
                    and item['turn'] not in (bound.get('cancelled'), bound.get('consumed'))):
                fields.update(interrupted=item['turn'])
                if bound.get('interrupted') != item['turn']:
                    fields['rev'] = revision()
            if bound.get('quota') and any(old.get(k)!=item.get(k) for k in
                    ('id','turn','leaf','size','inode','model','model_provider','effort','state')):
                fields.update(quota=None)
            if (fields.get('interrupted') and bound.get('interrupted')!=item['turn']
                    and (item.get('quota_at') or 0)>bound.get('bound_at',0)
                    and (bound['agent']=='codex'
                         or (bound['agent']=='agy' and item.get('model')
                             and (not item.get('quota_model') or item['model']==item['quota_model']))
                         or (item.get('model_provider')=='openai-codex'
                             and item.get('model') and item['model']==item.get('quota_model')))):
                source = item.get('quota_account')
                if self.b.private and (source or seen['session'].get('account')):
                    pair = accounts.bindings(self.b.history.memory)
                    if not source or source!=seen['session'].get('account') or not item.get('effort'):
                        fields['quota'] = dict(quota_resume.initial(fields['rev']),held=True,note=quota_resume.CHANGED)
                    else:
                        fields['quota'] = handoff.initial(fields['rev'],pair,source,item['model']+':'+item['effort'])
                elif bound['agent']=='agy':
                    fields['quota'] = quota_resume.initial(
                        fields['rev'],owner=item.get('owner'),hint_reset=item.get('quota_reset'),model=item.get('model'))
                else:
                    fields['quota'] = quota_resume.initial(fields['rev'])
            self.b.change(bound, **fields)
            if not same:
                print('recovery: anchor=1 agent=%s' % bound['agent'], flush=True)

    def for_message(self, thread, bound, messages):
        """Reconnect only for new chat input. Never use an old task as that input."""
        b = self.b
        deadline = time.monotonic() + 150  # allow the private project-trust prompt to complete
        recovered = False
        while not b.stopped.is_set() and time.monotonic() < deadline:
            with b.lock:
                rev, phase = bound['rev'], bound['phase']
                if phase == 'offline':
                    offline = bound.copy()
                if (b.topic(thread) is not bound or phase not in ('active','offline','restoring')
                        or any(m.get('_binding',rev) != rev for m in messages)):
                    raise Refused('会话已变化，这条消息没发给 Agent，请核对后重发。')
            if phase == 'active':
                try:
                    session = b.current(bound)
                except Refused:
                    if bound['rev'] != rev:
                        continue
                    if recovered or not bound.get('anchor'):
                        raise
                    # The input queue can beat the watcher immediately after login.
                    seen = b.observe(bound)
                    if seen is not None and not seen.get('exited'):
                        raise
                    if bound['rev']==rev:
                        b.disconnected(thread, bound)
                else:
                    if bound['rev']==rev:
                        return rev, session
            elif phase == 'offline':
                if (recovered or any(m.get('_replayed') for m in messages)
                        or 'resume' not in self.card(offline)['actions']):
                    raise Refused('没有可核对的连接，消息没发给 Agent。请用 /sessions 检查后重发。')
                recovered = True
                try:
                    self.perform(rev,'resume',incoming=True)
                except Refused as exc:
                    if bound['phase'] not in ('restoring','active'):
                        raise Refused('这条消息没发给 Agent。'+str(exc)+' 请核对后重发。') from None
                continue
            b.stopped.wait(.2)
        raise Refused('连接还没准备好，消息没发给 Agent，请核对后重发。')

    def stale_busy(self, run):
        with self.b.lock:
            return any(t.get('run') == run and t['phase'] == 'active' and t.get('restored_turn')
                       and t['restored_turn'] == (t.get('anchor') or {}).get('turn')
                       for t in self.b.state['topics'].values())

    def card(self, t):
        phase, agent = t['phase'], t['agent']
        actions = {}
        if phase == 'restoring':
            note = '正在核对原对话，请稍等。'
        elif phase == 'offline':
            anchor = t.get('anchor')
            check = not t.get('unverified') and recovery.validate(self.b.home, agent, anchor)
            note = '已断开，原话题已保留。'
            if check:
                note += '直接发消息就能接着聊。'
                actions['resume'] = '恢复原对话'
                if t.get('private'):
                    note += '恢复后使用本机原生 Pi 权限，保留原历史。'
                if agent == 'agy' and not anchor.get('native'):
                    note += '核对账号和历史后，下一条消息才会验证续接。'
                if recovery.can_continue(t, check[1]):
                    err_note = check[1].get('error_note') or (anchor or {}).get('error_note')
                    note += (err_note + '，任务尚未重发。' if err_note else '上一轮没有正常结束，任务尚未重发。')
                    actions['continue'] = '恢复并继续任务'
                elif check[1]['state'] == 'unknown':
                    note += '上次操作结果不确定，恢复后请先核对。'
            else:
                note += '未找到能核对的原对话。' if agent in recovery.HISTORY else '暂不支持恢复此 Agent 的历史。'
                actions['check'] = '重新检查'
            if agent != 'claude':
                actions['fresh'] = '新建对话'
            actions['forget'] = '关闭并归档' if check else '结束并删除话题'
        elif phase == 'active' and t.get('sending'):
            note = '续跑消息可能已送达，请查看会话，不会重复发送。'
        elif phase == 'active' and recovery.can_continue(t, t.get('anchor')):
            err_note = (t.get('anchor') or {}).get('error_note')
            note = (err_note + '，上一轮未完成，尚未自动重试。' if err_note
                    else '原对话已连接，上一轮中断，尚未继续。')
            actions['continue'] = '继续任务'
        else:
            return None
        extra = {}
        if t.get('quota') and 'continue' in actions:
            q = t['quota']
            note = q['note']
            if q.get('target'):
                actions.pop('continue')
                actions.update(handoff.actions(q))
                extra.update(reset=q.get('reset'),waiting=q['target'][0])
            if not t['quota'].get('held'):
                actions['cancel_timer'] = '取消自动继续'
        return dict(id=t['rev'], title=t['title'], note=note, actions=actions, at=t.get('disconnected_at'),**extra)

    def cards(self):
        with self.b.lock:
            topics = [t.copy() for t in self.b.state['topics'].values() if not t.get('closed')]
        return [card for t in topics if (card := self.card(t))]

    @staticmethod
    def quota_button(thread,card,action):
        from private_memory import digest
        return 'qh:'+digest([thread,card['id'],action])[:32]

    def saved_button(self,thread,data):
        t = self.b.topic(thread)
        if not t or not (t.get('quota') or {}).get('target') or t.get('closed'):
            return
        card = self.card(t)
        for action in (card or {}).get('actions',{}):
            if (action.startswith(('switch:','only:')) or action=='cancel_timer') and self.quota_button(thread,card,action)==data:
                return self.b.clock(),dict(kind='recover',topic=thread,rev=card['id'],action=action)

    def show(self, thread, t, *, force=False):
        card = self.card(t)
        if not card:
            if force:
                self.b.notice(thread, '当前没有可恢复的任务。')
            return
        key = (thread, card['id'], card['note'])
        if not force and key in self.presented:
            return
        buttons = []
        for action,label in card['actions'].items():
            if card.get('waiting') and (action.startswith(('switch:','only:')) or action=='cancel_timer'):
                button = dict(text=label,callback_data=self.quota_button(thread,card,action))
            else:
                button = self.b.button(label,kind='recover',topic=thread,rev=card['id'],action=action)
            buttons.append([button])
        remaining = (card.get('reset') or 0)-int(self.b.clock())
        suffix = ' 剩余 '+handoff.duration(remaining)+'。' if remaining>0 else ''
        text = '⚠️ ' + telegram_format.escape(card['title'] + '：' + card['note']+suffix)
        message = t.get('card')
        if message and not force:
            try:
                self.b.edit(message, text, buttons)
            except telegram_api.TelegramError as exc:
                if exc.kind != 'api' or exc.status != 400:
                    raise
                message = None
        if not message or force:
            message = self.b.say(thread, text, buttons=buttons)
        with self.b.lock:
            if t['rev'] == card['id']:
                if message != t.get('card'):
                    self.b.change(t, card=message)
                self.presented.add(key)

    def callback(self, thread, payload):
        if thread != payload['topic']:
            raise Refused('请在原话题操作。')
        action = payload['action']
        if action in ('fresh', 'forget') and not payload.get('confirmed'):
            note = ('将这个话题改接空白对话，不带入旧任务？' if action == 'fresh'
                    else '确认关闭并删除这个 Telegram 话题？已核实的对话可从 /sessions 找回，本机记录保留。')
            return self.b.say(thread, note, buttons=[[self.b.button('确认', **payload, confirmed=True),
                                                       self.b.button('取消', kind='dismiss')]])
        result = self.perform(payload['rev'], action, confirmed=payload.get('confirmed'))
        if (result or {}).get('card'):
            self.show(thread,self.b.topic(thread))

    def perform(self, rev, action, confirmed=False, *, incoming=False, automatic=None):
        if action == 'reopen':
            return self.b.conversations.reopen(rev)
        with self.b.lock:
            match = next(((int(k), t) for k, t in self.b.state['topics'].items() if t['rev'] == rev), None)
            if not match:
                raise Refused('操作已过期，请刷新或发 /sessions。')
            thread, t = match
            snapshot = t.copy()
        card = self.card(snapshot)
        managed = automatic and automatic.get('target') and automatic.get('ready') and action=='continue'
        if not card or action not in card['actions'] and not managed or (action in ('fresh', 'forget') and confirmed is not True):
            raise Refused('当前不能执行此操作，请刷新或发 /sessions。')
        if action.startswith(('switch:','only:')):
            old = snapshot['quota']
            try:
                new = handoff.choose(self.b.history.memory,old,action,int(self.b.clock()))
            except Conflict as exc:
                raise Refused(str(exc)) from None
            with self.b.lock:
                if (self.b.topic(thread) is not t or t['rev']!=rev or t.get('quota')!=old
                        or t.get('anchor')!=snapshot.get('anchor') or not recovery.can_continue(t,t.get('anchor'))
                        or t.get('unverified') or self.b.has_pending(thread)):
                    raise Refused(handoff.STALE)
                self.b.change(t,quota=new,rev=revision(),quota_notices=t.get('quota_notices',[])+quota_resume.notices(old,new))
            return {'card':self.card(t)}
        if action == 'cancel_timer':
            with self.b.lock:
                if t['rev']!=rev or not t.get('quota'):
                    raise Refused('定时已失效。')
                self.b.change(t,quota=None,rev=revision())
            return {}
        if action == 'check':
            self.show(thread, t, force=True)
            return {}
        if managed and snapshot['phase']=='active' and automatic.get('selected'):
            row = self.b.current(t)
            if row.get('account')!=automatic['target']:
                import agent_restart
                target = dict(thread=thread,op=revision(),rev=rev,run=snapshot['run'])
                status = agent_restart.advance(self.b,target,handoff=automatic)
                if status==agent_restart.BUSY and target.get('quiet'):
                    if self.b.stopped.wait(.4):
                        raise Refused('服务正在重启。')
                    status = agent_restart.advance(self.b,target,handoff=automatic)
                if status[0]!='ok':
                    raise Refused('原会话未就绪，尚未切换。')
                rev = t['rev']
        if action == 'forget':
            with self.b.lock:
                if t['rev'] != rev or t['phase'] != 'offline':
                    raise Refused('绑定已经变化。')
                self.b.change(t, phase='closing', rev=revision(), forget=True)
            self.b.finish_close(thread, t, t.get('card'), killed=True)
            return {}
        with self.b.lock:
            if t['rev'] != rev or self.b.topic(thread) is not t:
                raise Refused('这个操作已由其他设备处理。')
            if automatic and (t.get('quota')!=automatic or self.b.has_pending(thread)):
                raise Refused('已有新输入或定时已取消。')
            if t['phase'] == 'active':
                operation = None
            else:
                anchor = t.get('anchor')
                if action != 'fresh' and any(
                        other is not t and other['phase'] in ('restoring', 'active')
                        and (other.get('anchor') or {}).get('id') == anchor['id']
                        for other in self.b.state['topics'].values()):
                    raise Refused('原对话已在其他会话使用。')
                operation = revision()
                self.b.change(t, phase='restoring', operation=operation, rev=operation, fresh=action == 'fresh')
        if operation:
            self.restore(t)
        if action == 'continue':
            try:
                self.continue_turn(t, t['rev'] if operation else rev,automatic)
            except (KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print('recovery: continued=0 error=%s' % type(exc).__name__, flush=True)
                raise Refused('续跑结果未确认，请先查看会话，不会自动重发。') from None
        if incoming:
            print('recovery: automatic=1 agent=%s' % t['agent'], flush=True)
            return
        if action == 'resume' and t.get('interrupted'):
            self.show(thread, t)
        elif t.get('card'):
            try:
                message = '已接回原话题。' if action != 'continue' else '已提交继续任务，请查看会话。'
                if automatic and automatic.get('selected'):
                    message = '已切到 '+automatic['target'][0]+'，已提交继续任务，请查看会话。'
                if action == 'resume' and t['agent'] == 'agy' and not t.get('project'):
                    message = '已定位原历史，等待下一条消息验证续接。没有重发旧消息。'
                self.b.edit(t['card'], message)
            except telegram_api.TelegramError:
                pass  # call() reports delivery failures; the binding is already committed.
        return {'name': t['session'], 'run': t['run']}

    def check_available(self, t, path, rows, *, before_exit=False):
        for row in rows:
            if row['agent'] != t['agent'] or row['dead'] or before_exit and self.b.matches(t,row):
                continue
            if t['agent'] == 'agy':
                other = self.host.ask_agy(row, 'identity')
                if other.get('id') == t['anchor']['id']:
                    raise Refused('原对话正在另一个 Antigravity 窗口中使用。')
                if 'id' not in other and not before_exit:
                    # Failed or unstarted AGY windows have no live conversation; lsof still guards the DB file.
                    if not other.get('error'):
                        raise Refused('原对话可能仍被其他 Antigravity 窗口占用。')
            elif t['agent'] == 'pi':
                other_path = self.host.pi_pane_settings(row['name'])[1]
                if not other_path:
                    raise Refused('有 Pi 窗口无法核对历史，请先检查终端。')
                if other_path == str(path):
                    raise Refused('原对话正在另一个 Pi 窗口中使用。')
            else:
                other = recovery.capture(self.host, self.b.home, row, self.host.screen(row['name']))
                if other and other['id'] == t['anchor']['id']:
                    raise Refused('原对话正在另一个 Codex 窗口中使用。')
        # The current CLI can legitimately have its own transcript open until exit.
        if not before_exit and t['agent'] in ('codex', 'agy'):
            busy = subprocess.run(['/usr/sbin/lsof', '-nP', '-t', str(path)], capture_output=True, timeout=5)
            if busy.stdout or busy.returncode != 1 or busy.stderr:
                raise Refused('无法排除原对话仍在使用，请先检查终端。')

    def restore(self, t, *, restart=False):
        host, agent, op = self.host, t['agent'], t['operation']
        fresh = t.get('fresh')
        anchor = None if fresh else t.get('anchor')
        name = None
        try:
            rows = host.list_sessions()
            existing = [s for s in rows if s.get('candidate') == op]
            if restart and t.get('upgrading') and any(self.b.matches(t,s) for s in rows):
                # Service stopped before the original process exited. Never send a second quit.
                self.b.change(t,phase='active',rev=revision(),upgrading=False,operation=None)
                return
            check = recovery.validate(self.b.home, agent, anchor)
            if not fresh and not check:
                raise Refused('原对话或工作目录发生变化，未启动。')
            project = t.get('project') if agent == 'agy' else None
            if anchor and agent == 'agy':
                if bool(project) != bool(anchor.get('native')):
                    raise Refused('AGY 会话类型已变化，未恢复。')
                workspace = Path(project) if project else host.DATA.resolve() / 'agy/workspace'
                if str(workspace) != anchor['cwd']:
                    raise Refused('原 Antigravity 工作目录已变化。')
                if anchor.get('model'):
                    model_catalogs.agy_selection(host.AGENTS['agy']['command'], workspace,
                                                 anchor['model'], anchor.get('effort'))
            if restart:
                if len(existing) != 1:
                    raise Refused('未找到唯一的恢复窗口，请重新检查。')
                name = existing[0]['name']
            else:
                if not fresh:
                    self.check_available(t, check[0], rows)
                desired = t['session']
                if not host.NAME_RE.fullmatch(desired) or any(s['name'] == desired for s in rows):
                    desired = None
                options = {'project':project} if project else {}
                quota = t.get('quota') or {}
                if not fresh and quota.get('selected') and quota.get('ready'):
                    options['account'] = quota['target']
                name = host.create_session(agent,desired,candidate=op,resume=(anchor,check[0]) if check else None,**options)
            with self.b.session_lock(name):
                if name != t['session'] or t.get('archived_at'):
                    fallback = t['title'] if t.get('private') else t['session']
                    host.remember(name, nickname=t['title'].partition(' · ')[2] or fallback)
                deadline = time.monotonic() + 20
                last_item = None
                while time.monotonic() < deadline:
                    row = host.find_session(name)
                    if row.get('candidate') != op or row['dead']:
                        raise Refused('恢复窗口已变化。')
                    if row.get('_agent_process') and row['agent'] == agent:
                        raw = host.screen(name)
                        if project:
                            if not row.get('agy_native') or row.get('project') != project:
                                raise Refused('原生 AGY 项目不匹配。')
                            if host.ask_agy(row, 'ready').get('ready') is not True:
                                time.sleep(.35)
                                continue
                        if anchor and agent == 'agy' and not project:
                            identity = host.ask_agy(row, 'identity')
                            if 'id' in identity and not identity['id']:
                                result = host.ask_agy(row, 'restore', **{k: anchor[k] for k in
                                                      ('id', 'scope', 'owner', 'model', 'effort')})
                                if result.get('error'):
                                    raise Refused(result['error'])
                        item = recovery.capture(host, self.b.home, row, raw, restored=True)
                        if (fresh or item) and recovery.ready(host, agent, raw):
                            last_item = item
                            # The settings footer can arrive a frame after the native ID and input box,
                            # and AGY 1.5.31 reports the saved default model before applying --model/--effort.
                            if fresh or all(not anchor.get(k) or item.get(k) == anchor[k] for k in ('model','model_provider','effort')):
                                break
                    time.sleep(.35)
                else:
                    if last_item is None:
                        raise Refused('无法核对原对话或输入框未就绪。请检查登录、目录信任和模型设置。')
                    item = last_item
                if not fresh:
                    if any(item.get(k) != anchor.get(k) for k in ('id', 'cwd', 'inode', 'directory', 'path', 'owner', 'scope', 'records')):
                        raise Refused('启动后不是原对话，已停止接管。')
                    if any(anchor.get(k) and item.get(k) != anchor[k] for k in ('model', 'model_provider', 'effort')):
                        raise Refused('原模型或思考档位不可用，未切换。')
                current = host.find_session(name)
                if current['run'] != row['run'] or current.get('candidate') != op:
                    raise Refused('候选窗口已经变化。')
                quota = t.get('quota') or {}
                switching = not fresh and quota.get('selected') and quota.get('ready')
                if switching and (current.get('account')!=quota['target'] or not recovery.can_continue(t,item)
                        or any(item.get(k)!=anchor.get(k) for k in ('leaf','quota_account','quota_at'))):
                    raise Refused('接续身份或原任务已变化，未继续。')
                with self.b.lock:
                    if t['phase'] != 'restoring' or t['rev'] != op:
                        raise Refused('话题已经变化。')
                    interrupted = item['turn'] if not fresh and recovery.can_continue(t, item) else None
                    if interrupted and anchor.get('observed_busy'):
                        item['observed_busy'] = True
                    extra = {'project': row['project']} if row.get('private') else {}
                    if t.get('upgrading'):
                        extra.update(upgrading=False,upgraded=op)
                    self.b.change(t, phase='active', session=name, created=row['created'], pane=row['pane'], **extra,
                                  run=row['run'], rev=revision(), operation=None, anchor=item, interrupted=interrupted,
                                  restored_turn=item and item['turn'], last_reply=None if fresh else t.get('last_reply'),
                                  restored_reply=None if fresh else t.get('last_reply'),
                                  hinted=False if fresh else t['hinted'], switching=None, unverified=False,
                                  fresh=False, forget=False, quota=t.get('quota') if interrupted else None,
                                  consumed=None if fresh else t.get('consumed'), sending=None)
                print('recovery: %s=1 agent=%s' % ('fresh' if fresh else 'restored', agent), flush=True)
        except (Refused, RuntimeError, OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
            self.failed_restore(t, op, name)
            if isinstance(exc, Refused):
                raise
            raise Refused('恢复未成功，原记录已保留。请检查终端后再试。') from None
        if switching:
            # The pane is committed. A separate ledger failure must never tear it down.
            self.remember_account(item['dialog'],quota['target'])

    def remember_account(self,dialog,ref):
        try:
            accounts.remember(self.b.history.memory,dialog,ref)
        except (Conflict,OSError) as exc:
            print('recovery: account_save_error='+type(exc).__name__,flush=True)
            raise Refused('原话题已接回，账号选择尚未保存，未提交继续。') from None

    def failed_restore(self, t, op, name):
        print('recovery: restored=0 error=verification agent=%s' % t['agent'], flush=True)
        if name:
            try:
                row = self.host.find_session(name)
                if (row.get('candidate') == op and not row['attached']
                        and (row['dead'] or row['agent'] == t['agent'] and row.get('_agent_process'))):
                    self.host.close_session(name)
            except KeyError:
                pass  # candidate exited
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                print('recovery: candidate cleanup error=%s' % type(exc).__name__, flush=True)
        with self.b.lock:
            if t['phase'] == 'restoring' and t['rev'] == op:
                self.b.change(t, phase='offline', rev=revision(), operation=None, upgrading=False)

    def continue_turn(self, t, rev, automatic=None):
        name = t['session']
        with self.b.session_lock(name):
            row = self.b.current(t)
            raw = self.host.screen(name)
            item = recovery.capture(self.host, self.b.home, row, raw)
            if not item or not recovery.ready(self.host, t['agent'], raw):
                raise Refused('当前输入框未就绪，请检查菜单、草稿和运行状态。')
            anchor = t.get('anchor') or {}
            if (not recovery.can_continue(t, item) or t.get('unverified')
                    or any(item.get(k) != anchor.get(k) for k in ('id', 'inode', 'cwd', 'leaf', 'size', 'model', 'effort'))):
                raise Refused('上轮记录有变化，未继续，请先核对会话。')
            if automatic:
                from agent_restart import pane
                if (row.get('attached') or not pane(self.host,row) or t.get('progress')
                        or item.get('model_provider')!=anchor.get('model_provider')
                        or item.get('quota_at')!=anchor.get('quota_at') or not item.get('quota_at')):
                    raise Refused('等待原会话稳定。')
                if automatic.get('target'):
                    ref = automatic['target']
                    pair = accounts.bindings(self.b.history.memory)
                    if (ref!=row.get('account') or item.get('quota_account')!=automatic['source']
                            or not pair or pair[ref[0]].ref!=ref or not automatic.get('ready')
                            or ref!=automatic['source'] and not automatic.get('selected')):
                        raise Refused('执行账号尚未核验。')
                if t['agent']=='pi':
                    _, ident, _, leaf, state = recovery.pi_identity(self.host,name)
                    if (ident,leaf,state)!=(item['id'],item['leaf'],'idle'):
                        raise Refused('原会话未就绪。')
                if t['agent']=='agy' and row.get('agy_native') and not self.host.ask_agy(row,'ready').get('ready'):
                    raise Refused('AGY 正在等待终端操作或未就绪。')
            with self.b.lock:
                if automatic and (t.get('quota')!=automatic or self.b.has_pending(self.b.thread_for(t))):
                    raise Refused('定时已取消或有新输入。')
                if t['phase'] != 'active' or t['rev'] != rev or not recovery.can_continue(t, item):
                    raise Refused('已处理或已失效。')
                if automatic and automatic.get('selected'):
                    # Repair a crash after binding the candidate but before saving its preference.
                    self.remember_account(item['dialog'],automatic['target'])
                # Crash from here on is ambiguous: never enqueue this as a normal inbound retry.
                events = t.get('quota_notices',[])
                if automatic:
                    events = events+[quota_resume.event(automatic,'额度已恢复，续跑提交结果未确认。请核对原话题，不会重发。','resume')]
                self.b.change(t, consumed=item['turn'], interrupted=None, sending=True, rev=revision(),
                              quota=None,quota_notices=events)
            body = {'text': recovery.CONTINUE, 'id': 'resume:' + rev,
                    'voice_session': {'agent': t['agent'], 'created': t['created'], 'run': row['run']}}
            status, _ = self.host.deliver_message(name, body)
            if status != 200:
                raise Refused('续跑未确认，请查看会话，不会自动重发。')
            if automatic:
                with self.b.lock:
                    notices = [dict(e,note='额度已恢复，已向原话题提交继续指令。',submitted=True) if e['key']==events[-1]['key'] else e
                               for e in t['quota_notices']]
                    self.b.change(t,quota_notices=notices)
                print('quota: submitted=1 private=%d'%self.b.private,flush=True)
            print('recovery: continued=1 agent=%s' % t['agent'], flush=True)
