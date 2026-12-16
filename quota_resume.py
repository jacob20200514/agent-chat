"""Quota timers for verified bindings and private work orders. Never store prompts or login data."""
import datetime
import hashlib
import json
import math
import shlex
import sqlite3
import subprocess

import agy_session
import model_catalogs

CST = datetime.timezone(datetime.timedelta(hours=8))
PROBE_ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error, subprocess.SubprocessError)
WAIT = '额度不足，正在核对恢复时间。'
CHANGED = '额度账号与原会话不一致，未自动继续。请核对登录。'
READY = '额度已恢复，等待原会话空闲。'


class Exhausted(Exception):
    """A provider refusal before any completed step; never a network timeout."""


def identity(home,agent):
    # Compare the local account identifiers only. Do not log, forward or retain the auth payloads.
    account = json.loads((home/'.codex/auth.json').read_text()).get('tokens') or {}
    ident = account.get('account_id')
    if not ident:
        return None
    if agent=='pi':
        pi = json.loads((home/'.pi/agent/auth.json').read_text()).get('openai-codex') or {}
        if pi.get('accountId')!=ident:
            return None
    return hashlib.sha256(ident.encode()).hexdigest()


def read(home,command,agent,model=None):
    if agent=='agy':
        argv = shlex.split(command)
        owner = agy_session.account(argv,home)
        if not owner:
            return None,[]
        windows = model_catalogs.agy_limits(command,home,model)
        if agy_session.account(argv,home)!=owner:
            return None,[]
        return owner,windows
    owner = identity(home,agent)
    if not owner:
        return None,[]
    data = model_catalogs.codex_usage(command,home)
    if identity(home,agent)!=owner:
        return None,[]
    return owner,data['windows']


def stamp(at):
    return datetime.datetime.fromtimestamp(at,CST).strftime('%m月%d日 %H:%M:%S（北京）')


def initial(key,*,owner=None,hint_reset=None,model=None):
    q = dict(key=key,check=0,note=WAIT)
    if owner:
        q['owner'] = owner
    if hint_reset:
        q['hint_reset'] = hint_reset
    if model:
        q['model'] = model
    return q


def probe(q,home,command,agent,now):
    """Only poll at a deadline. A missing window is not evidence of new capacity."""
    q = dict(q,ready=False)
    try:
        owner,windows = read(home,command,agent,q.get('model')) if agent=='agy' else read(home,command,agent)
    except PROBE_ERRORS as exc:
        print('quota: read_error='+type(exc).__name__,flush=True)
        return dict(q,check=now+300,note='暂时读不到额度，5 分钟后重新核对，不重发任务。')
    if not owner or q.get('owner',owner)!=owner:
        return dict(q,held=True,note=CHANGED)
    if (not windows or any(type(w['used']) not in (int,float) or not 0<=w['used']<=100 for w in windows)
            or not set(q.get('windows',())).issubset(w['minutes'] for w in windows)):
        return dict(q,check=now+300,note='额度未读全，5 分钟后重新核对，不重发任务。')
    q = dict(q,owner=owner,windows=[w['minutes'] for w in windows])
    hint = q.get('hint_reset')
    valid_hint = type(hint) in (int,float) and now<hint<now+366*86400
    full = [w for w in windows if w['used']>=100]
    if full:
        times = [w.get('reset_at') for w in full]
        if not all(type(t) in (int,float) and now<t<now+366*86400 for t in times):
            if valid_hint:
                reset = math.ceil(hint)
                return dict(q,full=True,reset=reset,check=reset+5,
                            note='额度预计 '+stamp(reset)+' 恢复。届时复查，有余额再自动继续。')
            return dict(q,full=True,check=now+300,note='额度已用尽，未取得有效恢复时间，每 5 分钟复查。')
        reset = math.ceil(max(times + ([hint] if valid_hint else [])))
        return dict(q,full=True,reset=reset,check=reset+5,
                    note='额度预计 '+stamp(reset)+' 恢复。届时复查，有余额再自动继续。')
    if valid_hint:
        reset = math.ceil(hint)
        return dict(q,full=True,reset=reset,check=reset+5,
                    note='额度预计 '+stamp(reset)+' 恢复。届时复查，有余额再自动继续。')
    if not q.get('full'):
        # The upstream error may be a model-specific rate limit, not an exhausted account.
        if q.get('unconfirmed'):
            return dict(q,held=True,note='账号窗口未显示耗尽，无法确认中断原因。未自动重试。')
        return dict(q,unconfirmed=True,check=now+60,note='额度与中断提示不一致，1 分钟后再核对。')
    return dict(q,ready=True,check=now+60,note=READY)


def notify(label,key,note):
    from private_health import queue_alert
    return queue_alert('Agentschat · 额度与续跑',label+' · '+note,'agentschat:quota:'+key)


def event(q,note,stage):
    msg = dict(key=q['key']+':'+stage,note=note)
    if 'target' in q:
        msg.update(handoff=q,stage=stage)
    return msg


def notices(old,new):
    if 'target' in new:
        return [] if new.get('ready') or new.get('deferred') else [event(new,new['note'],'status')]
    if new.get('held'):
        return [event(new,new['note'],'held')]
    if new.get('full') and not old.get('full'):
        return [event(new,new['note'],'wait')]
    if not old['check'] and not new['ready']:
        return [event(new,new['note'],'checking')]
    return []


def dispatch(b,thread,t):
    while True:
        with b.lock:
            events = t.get('quota_notices')
            if not events:
                return
            e = events[0]
        label = ('助手' if b.private else '工作 Bot')+' · '+t['agent']+' · 话题 '+str(thread)
        if 'handoff' in e:
            from account_notice import record
            from task_runtime import Tasks
            q = e['handoff']
            if e['stage']=='resume' or q==t.get('quota'):
                with Tasks(b.history.memory).write() as sql:
                    record(sql,q,resumed=e.get('submitted'),uncertain=e['stage']=='resume' and not e.get('submitted'))
        else:
            notify(label,e['key'],e['note'])
        with b.lock:
            b.change(t,quota_notices=t['quota_notices'][1:])


def tick(b,batch=None):
    from topic_recovery import Refused
    import account_handoff
    batch = {} if batch is None else batch
    with b.lock:
        topics = [(int(k),t) for k,t in b.state['topics'].items() if t.get('quota') or t.get('quota_notices')]
    for thread,t in topics:
        with b.lock:
            q,rev = t.get('quota'),t['rev']
            due = (q and not q.get('held') and t['phase'] in ('active','offline') and not t.get('closed')
                   and not t.get('unverified') and not b.has_pending(thread) and account_handoff.due(q,b.clock()))
        if due:
            cmd = b.host.AGENTS['agy']['command'] if t['agent']=='agy' else b.host.AGENTS['codex']['command']
            updated = (account_handoff.probe(b.history.memory,q,int(b.clock()),batch) if 'target' in q else
                       probe(q,b.home,cmd,t['agent'],int(b.clock())))
            if updated is None:
                continue  # still checking; no timer or permission changes
            with b.lock:
                if t.get('quota')!=q or t['rev']!=rev or b.topic(thread) is not t or b.has_pending(thread):
                    continue
                b.change(t,quota=updated,quota_notices=t.get('quota_notices',[])+notices(q,updated))
            if updated['ready']:
                try:
                    b.recovery.perform(rev,'continue',automatic=updated)
                except Refused:
                    with b.lock:
                        if t.get('quota')==updated and t['phase']=='offline':
                            stopped = dict(updated,held=True,note='额度已恢复，原会话无法自动接回，请在原话题核对。')
                            b.change(t,quota=stopped,quota_notices=t.get('quota_notices',[])+notices(updated,stopped))
        try:
            dispatch(b,thread,t)
        except PROBE_ERRORS as exc:
            print('quota: alert_error='+type(exc).__name__,flush=True)


def serve(b):
    from topic_recovery import Refused
    from account_handoff import Round
    checked = False
    pending = {}
    while not b.stopped.is_set():
        try:
            pending = {k:v for k,v in pending.items() if 0<=b.clock()-v[0]<30}
            batch = Round(pending)
            tick(b,batch)
            if getattr(b,'quota_jobs',None):
                jobs(b.quota_jobs,b.host.AGENTS['codex']['command'],batch)
                import account_notice
                account_notice.flush(b,b.quota_jobs)
            if not checked:
                print('quota: timers_checked=1 private=%d'%b.private,flush=True)
                checked = True
        except (Refused,*PROBE_ERRORS) as exc:
            print('quota: timer_error='+type(exc).__name__,flush=True)
        b.stopped.wait(5)


def jobs(tasks,command,batch=None):
    """A queued quota run owns its original occurrence. Pause, cancellation and stale generations win."""
    from task_runtime import decode, FIELDS, JOIN
    from private_state import pack
    now = tasks.now()
    batch = {} if batch is None else batch
    with tasks.m.locked() as db:
        rows = [decode(r) for r in db.sql.execute(FIELDS+JOIN+
                "where r.phase='quota' and not p.paused and r.retry<=?",(now,))]
    for run in rows:
        q = run['result']['quota']
        if 'target' in q:
            import account_handoff
            new = account_handoff.probe(tasks.m,q,now,batch)
            if new is not None:
                account_handoff.save_job(tasks,run,q,new)
            continue
        new = probe(q,tasks.m.root.parent.parent,command,'pi',now)
        ready = new['ready']
        events = notices(q,new)
        if ready:
            events.append(event(new,'额度已恢复，后台工作单将重新排队。','resumed'))
        phase = 'queued' if ready else 'blocked' if new.get('held') else 'quota'
        result = dict(run['result'],quota=new,text=new['note'])
        with tasks.write() as sql:
            changed = sql.execute("""update task_runs set phase=?,result=?,updated=?,retry=?,delivery=?
                where id=? and generation=? and phase='quota'
                and exists(select 1 from task_plans p where p.id=task_runs.plan and not p.paused)""",
                (phase,pack(result),now,new['check'] if phase=='quota' else 0,'ready' if phase=='blocked' else None,
                 run['id'],run['generation'])).rowcount
            if changed:
                for e in events:
                    message = dict(e,label='助手 · 后台任务 '+run['id'][:8])
                    sql.execute("insert or ignore into settings values(?,?)",('quota_notice:'+e['key'],pack(message)))
    # A local alert queue outage must not delay an eligible worker. Keep its handoff until acknowledged.
    with tasks.m.locked() as db:
        pending = db.sql.execute("select name,value from settings where name glob 'quota_notice:*' order by rowid").fetchall()
    for key,data in pending:
        message = json.loads(data)
        notify(message['label'],message['key'],message['note'])
        with tasks.write() as sql:
            sql.execute("delete from settings where name=?",(key,))
