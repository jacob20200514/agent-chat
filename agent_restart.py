"""One rolling restart for both verified bots. Never restore an offline topic to upgrade it."""
import hashlib
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path

import model_catalogs
import recovery
import telegram_api
from topic_recovery import Refused, revision

FILE = 'agent-restart.json'
CHANGED = ('skip', '话题已变更或断开')
UNVERIFIED = ('skip', '尚无可核实的历史或模型')
BUSY = ('wait', '任务或消息处理中')
MANUAL = ('wait', '等待终端、草稿或人工操作')
ERRORS = (Refused, OSError, KeyError, RuntimeError, ValueError, subprocess.SubprocessError)


def pane(host, row):
    fields = host.tmux('display-message', '-p', '-t', host.target(row['name']),
                       host.PANE_IDENTITY + '\t#{session_attached}\t#{session_windows}\t#{window_panes}\t#{pane_in_mode}').strip().split('\t')
    if fields[1:] == ['0', '1', '1', '0'] and hashlib.sha256(fields[0].encode()).hexdigest()[:24] == row['pane']:
        return fields[0].split(':')[3]


def is_blank_session(b, t, row):
    """True only when an idle work topic is proven to have no on-disk transcript yet (new or after /clear)."""
    if b.private or t.get('anchor') or t.get('unverified') or t.get('sending') or t.get('interrupted'):
        return False
    agent, host = t['agent'], b.host
    if agent == 'pi':
        name = row.get('name')
        if not name:
            return False
        try:
            filename, ident, _, _, busy = recovery.pi_identity(host, name)
        except ERRORS:
            return False
        return busy == 'idle' and bool(ident) and (not filename or not Path(filename).exists())
    if agent == 'agy' and row.get('agy_native'):
        ident = host.ask_agy(row, 'identity')
        return ('id' in ident and ident['id'] is None and not ident.get('working')
                and host.ask_agy(row, 'ready').get('ready') is True)
    return False


def idle(b, t, *, handoff=None):
    """Run again under the same lock as web input. A final answer needn't mean an idle CLI."""
    agent, host = t['agent'], b.host
    seen = b.observe(t)
    if not seen or seen.get('exited'):
        return CHANGED
    if seen.get('unknown') or seen.get('starting'):
        return BUSY
    row, raw = seen['session'], seen['raw']
    if row['attached'] or row.get('agy_warning') or row.get('agy_unavailable'):
        return MANUAL
    if seen['working'] or t.get('progress') or host.busy(raw,agent):
        return BUSY
    if not recovery.ready(host,agent,raw):
        return MANUAL
    anchor = t.get('anchor')
    if handoff and (not anchor or not b.private or agent!='pi' or t.get('quota')!=handoff or not handoff.get('selected')
                    or not handoff.get('ready') or not recovery.can_continue(t,anchor)
                    or not anchor.get('quota_at') or anchor.get('quota_account')!=handoff['source']
                    or row.get('account')!=handoff['source']):
        return UNVERIFIED
    if not anchor:
        if not is_blank_session(b, t, row):
            return UNVERIFIED
        reply = b.next_pi_reply(t,seen) if agent == 'pi' or row.get('agy_native') else seen['reply']
        if reply and reply.get('id') != t['last_reply'] and reply.get('text'):
            return BUSY
        if not pane(host,row):
            return MANUAL
        return None
    if t.get('switching') or t.get('unverified') or t.get('sending') or t.get('interrupted') and not handoff:
        return UNVERIFIED
    if b.private and not row.get('native_pi'):
        return ('skip','旧版沙箱需手动处理')
    if agent == 'pi':
        _, ident, _, leaf, busy = recovery.pi_identity(host,row['name'])
        if busy == 'busy':
            return BUSY
        if ident and ident != anchor['id']:
            return UNVERIFIED
        # The Pi hook can get a new leaf just before watch_topic() advances the anchor.
    if agent == 'agy' and row.get('agy_native') and not host.ask_agy(row,'ready').get('ready'):
        return MANUAL
    reply = b.next_pi_reply(t,seen) if agent == 'pi' or row.get('agy_native') else seen['reply']
    if reply and reply.get('id') != t['last_reply'] and reply.get('text'):
        return BUSY
    item = recovery.capture(host,b.home,row,raw)
    allowed = ('error',) if handoff else ('done','cancelled')
    if not item or not item.get('model') or item['state'] not in allowed:
        return UNVERIFIED
    if agent == 'pi' and not item.get('model_provider'):
        return UNVERIFIED
    if item != anchor:
        # The watcher may be just about to commit the end of this turn.
        return BUSY if item['id']==anchor['id'] and item['size']>anchor['size'] else UNVERIFIED
    if agent == 'pi' and leaf and not recovery.pi_leaf_matches(
            recovery.journal(b.home, 'pi', item.get('dialog')) / item['path'], leaf, item['leaf']):
        return UNVERIFIED
    if not recovery.validate(b.home,agent,item) or bool(item.get('dialog')) != b.private:
        return UNVERIFIED
    if not pane(host,row):
        return MANUAL
    return None


def quit_agent(b, t, row, old):
    """Target only this pane; never press Enter on a draft or a different generation."""
    host, agent, name = b.host, row['agent'], row['name']
    fresh = bool(t.get('fresh'))
    if (b.stopped.is_set() or pane(host,row) != old or host.find_session(name)['run'] != row['run']
            or not t.get('upgrading') or (not fresh and not t.get('anchor'))):
        raise Refused('终端已经变化')
    if agent == 'agy':
        if row.get('agy_native') and not host.ask_agy(row,'ready').get('ready'):
            raise Refused('AGY 等待终端操作')
        if fresh:
            ident = host.ask_agy(row, 'identity')
            if 'id' not in ident or ident['id'] is not None or pane(host, row) != old:
                raise Refused('AGY 状态已变化')
        elif recovery.capture(host,b.home,row,'') != t['anchor'] or pane(host,row) != old:
            raise Refused('AGY 状态已变化')
        host.tmux('kill-pane','-t',old)  # managed supervisor handles SIGHUP
    else:
        raw = host.screen(name)
        if not recovery.ready(host,agent,raw):
            raise Refused('编辑器或历史已经变化')
        if fresh:
            if not is_blank_session(b, t, row):
                raise Refused('编辑器或历史已经变化')
        elif recovery.capture(host,b.home,row,raw) != t['anchor']:
            raise Refused('编辑器或历史已经变化')
        host.tmux('send-keys','-t',old,'-l','/quit')
        time.sleep(.4)
        raw = host.screen(name)
        typed = (host.pi_editor_text(raw) == '/quit' if agent == 'pi' else
                 any(line.strip()=='› /quit' for line in raw.rstrip().splitlines()[-12:]))
        live = host.find_session(name)
        if fresh:
            unchanged = is_blank_session(b, t, live)
        else:
            check = recovery.validate(b.home,agent,t.get('anchor'))
            unchanged = bool(check and check[1]['size'] == t['anchor']['size'])
        if (not typed or not unchanged or host.busy(raw,agent)
                or live['run'] != row['run'] or pane(host,live) != old or b.stopped.is_set() or not t.get('upgrading')):
            raise Refused('未提交退出，请核对编辑器')
        host.tmux('send-keys','-t',old,'Enter')
    deadline = time.monotonic()+12
    while time.monotonic()<deadline and not b.stopped.wait(.15):
        if old not in host.tmux('list-panes','-a','-F','#{pane_id}').splitlines():
            return
    raise Refused('尚未确认退出')


def advance(b, target, *, handoff=None):
    thread, op = target['thread'], target['op']
    t = b.topic(thread)
    if t and t.get('upgraded')==op:
        return 'ok',''
    if not t or t['phase']!='active' or t['rev']!=target['rev'] or t.get('run')!=target['run']:
        return CHANGED
    if t['agent'] not in recovery.HISTORY:
        return 'skip','该引擎暂不支持精确恢复'
    if not target['run']:
        return UNVERIFIED
    with b.lock:
        if b.has_pending(thread):
            return BUSY
    reason = idle(b,t,handoff=handoff)
    if reason:
        target.pop('quiet',None)
        return reason
    # Require two polls with the same last turn. A just-pasted request can precede native busy.
    anchor = t.get('anchor')
    fresh = anchor is None
    proof = (['fresh', t.get('switching'), b.last_input.get(t['run'])] if fresh
             else [anchor['size'],anchor.get('log_size'),b.last_input.get(t['run'])])
    if target.get('quiet') != proof:
        target['quiet'] = proof
        return BUSY
    with b.session_lock(t['session']):
        if t['rev']!=target['rev'] or t.get('run')!=target['run']:
            return CHANGED
        reason = idle(b,t,handoff=handoff)
        if reason:
            target.pop('quiet',None)
            return reason
        row = b.current(t)
        old = pane(b.host,row)
        if not old:
            return MANUAL
        if t.get('anchor') != anchor:
            return BUSY
        if fresh:
            if not is_blank_session(b, t, row):
                return UNVERIFIED
        else:
            path = recovery.validate(b.home,t['agent'],anchor)
            if not path:
                return UNVERIFIED
            b.recovery.check_available(t,path[0],b.host.list_sessions(),before_exit=True)
            if row.get('agy_native'):
                model_catalogs.agy_selection(b.host.AGENTS['agy']['command'], Path(row['project']),
                                             t['anchor']['model'], t['anchor'].get('effort'))
        with b.lock:
            if b.topic(thread) is not t or t['rev']!=target['rev'] or t['phase']!='active':
                return CHANGED
            if (t.get('anchor') != anchor or b.has_pending(thread) or proof[-1]!=b.last_input.get(t['run'])
                    or handoff and t.get('quota')!=handoff):
                return BUSY
            b.change(t,phase='restoring',rev=op,operation=op,upgrading=True,fresh=fresh)
        try:
            quit_agent(b,t,row,old)
        except ERRORS:
            if not b.stopped.is_set() and t.get('operation')==op:
                # No second exit. If it exited late the normal watcher handles disconnection.
                b.change(t,phase='active',rev=revision(),operation=None,upgrading=False)
            raise
    # Recovery can reuse this same session name; it takes its own session lock.
    if b.stopped.is_set() or t.get('operation')!=op:
        return CHANGED
    b.recovery.restore(t)
    return 'ok',''


def summary(job):
    targets = job['targets']
    counts = Counter(t['status'] for t in targets)
    waiting = counts['wait']
    label = job.get('label') or '全局升级'
    title = f'⏳ {label}中' if waiting else (f'{label}结束' if counts['failed'] or counts['skip'] else f'✅ {label}完成')
    private = sum(t['private'] for t in targets)
    lines = [title, f'工作 Agent {len(targets)-private} · 助手 {private}',
             '成功 %d · 等待 %d · 跳过 %d · 失败 %d' %
             (counts['ok'],waiting,counts['skip'],counts['failed'])]
    reasons = Counter((t['private'],t['reason']) for t in targets if t.get('reason'))
    for (personal,reason),n in reasons.items():
        lines.append(('助手' if personal else '工作')+f' · {reason} × {n}')
    if waiting:
        lines.append('空闲后自动处理，无需再次发送。')
    if counts['failed']:
        lines.append('请用 /sessions 或终端核对，未重发旧任务。')
    return '\n'.join(lines)


class Restarts:
    def __init__(self, channels):
        self.channels = channels
        self.host = channels.host
        self.lock = threading.Lock()
        self.worker = None

    def bots(self):
        work, personal = self.channels.work,self.channels.personal
        if not personal and (self.host.DATA / 'assistant/telegram.json').exists():
            return ()
        bots = (work,personal) if personal else (work,)
        if any(not b.ready.is_set() or not b.verified.is_set() or b.stopped.is_set()
               or b.user != work.user or b.state['owner'][1]!=work.user for b in bots):
            return ()
        return bots

    def resume(self):
        with self.lock:
            bots = self.bots()
            if bots:
                print('restart: ready=1 verified_bots=%d' % len(bots), flush=True)
                if (self.host.DATA / FILE).exists():
                    self.launch()

    def request(self, source, thread, *, agents=None, label=None, target_account=None, unset_account=False):
        with self.lock:
            bots = self.bots()
            if source is not None and source not in bots:
                raise Refused('Bot 还没全部就绪，未开始升级，请稍后再发。')
            if not bots:
                return dict(queued=0, skipped=0, note='全站默认账号已保存；Bot 尚未就绪，新会话将直接使用新账号。')
            job = self.host.load(FILE,None)
            owners = [b.state['owner'] for b in bots]
            if job and job['owners']==owners:
                msg = '已有'+str(job.get('label') or '全局升级')+'在处理，未重复启动。\n'+summary(job)
                if source is not None:
                    source.notice(thread, msg)
                return dict(queued=0, skipped=0, busy=True, note=msg)
            else:
                targets = []
                skipped_codex = 0
                for b in bots:
                    rows = {r['name']: r for r in b.host.list_sessions()} if (target_account is not None or unset_account) else {}
                    with b.lock:
                        for key,t in b.state['topics'].items():
                            if t['phase']!='active' or t.get('closed'):
                                continue
                            if agents is not None and t['agent'] not in agents:
                                continue
                            if target_account is not None or unset_account:
                                live = rows.get(t.get('session')) or {}
                                current = live.get('account')
                                desired = None if unset_account else target_account
                                if current == desired:
                                    continue
                                if t['agent'] == 'codex' and t.get('anchor'):
                                    skipped_codex += 1
                                    targets.append(dict(private=b.private,thread=int(key),run=t.get('run'),rev=t['rev'],
                                                        op=revision(),status='skip',
                                                        reason='Codex 已有会话保留原账号，新会话已切换'))
                                    continue
                            targets.append(dict(private=b.private,thread=int(key),run=t.get('run'),rev=t['rev'],
                                                op=revision(),status='wait',reason=''))
                if not targets:
                    msg = ('没有需要切换的运行中话题，新会话已立即生效。' if label else '没有运行中的话题，无需升级。')
                    if source is not None:
                        source.notice(thread, msg)
                    return dict(queued=0, skipped=0, note=msg)
                job = dict(owners=owners,origin=source.private if source is not None else 0,targets=targets)
                if label:
                    job['label'] = label
                job['shown'] = summary(job)
                done = all(t['status']!='wait' for t in targets)
                job['card'] = source.say(thread,job['shown']) if source is not None else None
                self.host.save(FILE,None if done else job)
                print('restart: accepted=1 targets=%d' % len(targets),flush=True)
            if not all(t['status']!='wait' for t in job['targets']):
                self.launch()
            queued = sum(t['status']=='wait' for t in job['targets'])
            return dict(queued=queued, skipped=skipped_codex, note=job['shown'])

    def switch_account(self, slot, target_ref, *, source=None, thread=None):
        label = f'账号切换到 {slot}' if slot else '恢复单账号 A'
        return self.request(source, thread, agents=('pi', 'codex'), label=label,
                            target_account=target_ref, unset_account=slot is None)

    def launch(self):
        if not self.worker or not self.worker.is_alive():
            self.worker = threading.Thread(target=self.run,daemon=True,name='topic-restart')
            self.worker.start()

    def run(self):
        while not self.channels.work.stopped.is_set():
            with self.lock:
                job = self.host.load(FILE,None)
                bots = self.bots()
                if not job or not bots or job['owners']!=[b.state['owner'] for b in bots]:
                    self.worker = None
                    return
            try:
                done = self.tick(job)
            except (OSError,telegram_api.TelegramError) as exc:
                print('restart: journal or card error='+type(exc).__name__,flush=True)
                self.channels.work.stopped.wait(10)
                continue
            if not done:
                self.channels.work.stopped.wait(2)

    def tick(self,job):
        bots = self.bots()
        if not bots or job['owners']!=[b.state['owner'] for b in bots]:
            return True
        changed = False
        for target in job['targets']:
            if target['status']!='wait':
                continue
            b = bots[int(target['private'])]
            previous = target.copy()
            try:
                status,reason = advance(b,target)
            except ERRORS as exc:
                tb = exc.__traceback__
                while tb and tb.tb_next:
                    tb = tb.tb_next
                loc = '%s:%d' % (Path(tb.tb_frame.f_code.co_filename).name, tb.tb_lineno) if tb else '?'
                print('restart: target error=%s at=%s' % (type(exc).__name__, loc), flush=True)
                status,reason = 'failed','退出或恢复未核实'
            target.update(status=status,reason=reason)
            changed |= previous != target
            if status!='wait':
                self.host.save(FILE,job)
                changed = False
                print('restart: %s=1 private=%d' % (status,b.private),flush=True)
        text = summary(job)
        done = all(t['status']!='wait' for t in job['targets'])
        if changed:
            self.host.save(FILE,job)
        if job['shown']!=text or done:
            if job.get('card') is not None and job['shown']!=text:
                source = bots[int(job['origin'])]
                try:
                    source.edit(job['card'],text)
                except telegram_api.TelegramError as exc:
                    if exc.kind!='api' or 'not found' not in exc.description.lower():
                        raise
                    job['card'] = source.say(None,text)
            job['shown'] = text
            self.host.save(FILE,None if done else job)
        return done
