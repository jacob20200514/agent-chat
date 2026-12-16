"""A quota report can offer a choice, never pick an account. Only a fresh UI action can change target."""
import concurrent.futures
import json
import secrets
import threading

import private_accounts as pa
from private_memory import Conflict, digest
from private_state import pack
from quota_resume import stamp, WAIT, CHANGED, READY
from account_notice import record

STALE = '建议已过期，请查看最新状态。'
POOLS = {s:concurrent.futures.ThreadPoolExecutor(max_workers=2,thread_name_prefix='usage-'+s) for s in 'AB'}


def initial(key,pair,source,model):
    refs = {s:x.ref for s,x in pair.items()}
    q = dict(key=key,source=source,target=source,refs=refs,model=model,check=0,note=WAIT)
    if source not in refs.values() or len(refs)!=2:
        q.update(held=True,note=CHANGED)
    return q


def duration(seconds):
    h,r = divmod(max(0,seconds),3600)
    m,s = divmod(r,60)
    return ' '.join('%d %s'%(v,u) for v,u in ((h,'小时'),(m,'分钟'),(s,'秒')) if v) or '0 秒'


def actions(q):
    if not q.get('offer') or q.get('held') or q.get('selected') or q.get('only'):
        return {}
    target = q['other'][0]
    return {'switch:'+q['offer']:'切到 '+target+('，立即继续' if q['instant'] else '，恢复后继续'),
            'only:'+q['offer']:'只等 '+q['source'][0]}


def due(q,now):
    return not q.get('held') and min(q['check'],q.get('compare',q['check']))<=now


def waiting(q,report,now):
    label = report.binding.slot
    prefix = ('已选 '+label+' · ' if q.get('selected') else label+' · ')
    status = report.status
    if status in ('stale','login','unsupported'):
        return dict(q,held=True,note=prefix+'登录或模型不可用，需核对。')
    if status=='unknown' or (q.get('windows') and not set(q['windows']).issubset(
            w['minutes'] for w in report.windows)):
        return dict(q,check=now+300,note=prefix+'额度未读全，5 分钟后复查。',fault='unknown')
    q['windows'] = [w['minutes'] for w in report.windows]
    if status=='exhausted':
        at = report.reset
        return dict(q,full=True,reset=at,check=at+5 if at else now+300,
                    note=prefix+('等待恢复，预计 '+stamp(at)+'，到时复查并继续。' if at else
                                  '额度已耗尽，恢复时间未知，5 分钟后复查。'))
    if status!='available':
        raise Conflict('额度状态未确认。')
    if not q.get('full') and not q.get('selected'):
        if q.get('unconfirmed'):
            return dict(q,held=True,note='账号窗口未显示耗尽，需核对中断原因。')
        return dict(q,unconfirmed=True,check=now+60,note='额度与中断提示不一致，1 分钟后再核对。')
    return dict(q,ready=True,check=now+60,note=prefix+READY)


class Round(dict):
    """Carry only unfinished timer checks, scoped to the exact wake-up that started them."""
    def __init__(self,pending):
        super().__init__()
        self.pending = pending
        self.polled = set()

    def ready(self,future):
        if future not in self.polled:
            self.polled.add(future)
            concurrent.futures.wait([future],timeout=.04)
        return future.done()


def probe(memory,old,now,batch=None):
    # Share only concurrent snapshots, never an authorization or a previous polling round.
    pair = pa.bindings(memory)
    q = {k:v for k,v in old.items() if k not in
         ('offer','instant','other','earlier','compare','reset','fault','deferred')}
    q['ready'] = False
    if old.get('held') or {s:x.ref for s,x in pair.items()}!=q['refs']:
        return dict(q,held=True,note=CHANGED)
    batch = {} if batch is None else batch
    timer = isinstance(batch,Round)
    def submit(binding,alternate=False):
        key = (binding,q['model'])
        wake = (key,q['key'],'offer' if alternate else (old['check'],old.get('compare'),q.get('selected')))
        if timer:
            past = batch.pending.pop(wake,None)
            if past and 0<=now-past[0]<30:
                return wake,past
        if key not in batch:
            batch[key] = POOLS[binding.slot].submit(pa.check,memory,binding,q['model'],now)
        return wake,(now,batch[key])
    target = pair[q['target'][0]]
    other = pair['B' if target.slot=='A' else 'A']
    primary,first = submit(target)
    alternate,second = (None,None) if q.get('only') or q.get('selected') else submit(other,True)
    if timer and not batch.ready(first[1]):
        batch.pending[primary] = first
        if second:
            batch.pending[alternate] = second
        return None
    a = first[1].result()
    q = waiting(q,a,now)
    if not second or a.status!='exhausted' or q.get('fault'):
        return q
    if timer and not second[1].done():
        batch.pending[alternate] = second
        q.update(deferred=second[0],compare=now+1)
        return q
    b = second[1].result()
    if b.status in ('available','exhausted'):
        windows = [w['minutes'] for w in b.windows]
        if not set(old.get('alternateWindows',())).issubset(windows):
            q['note'] += ' '+other.slot+' 额度窗口未读全。'
            return dict(q,compare=now+300,fault='alternate')
        q['alternateWindows'] = windows
    if b.status not in ('available','exhausted'):
        reason = dict(login='未登录',stale='登录已变更',unsupported='不支持当前模型档位').get(b.status,'额度未读全')
        q['note'] += ' '+other.slot+reason+'。'
        if b.status=='unknown':
            q.update(compare=now+300,fault='alternate')
        return q
    instant = b.status=='available'
    if not instant:
        if not (a.reset and b.reset and now<b.reset<a.reset):
            q['note'] += ' '+other.slot+' 已耗尽，'+('预计 '+stamp(b.reset)+' 恢复。' if b.reset else '恢复时间未知。')
            if not b.reset:
                q['compare'] = now+300
            return q
        q['compare'] = b.reset+5
    q.update(other=other.ref,instant=instant,earlier=b.reset,
             offer=digest([q['key'],q['target'],other.ref,instant,a.reset,b.reset])[:20])
    q['note'] += ' '+other.slot+(' 现在可用。' if instant else ' 预计 '+stamp(b.reset)+' 恢复，可少等 '+duration(a.reset-b.reset)+'。')
    q['note'] += '不操作仍等 '+target.slot+'。'
    return q


def choose(memory,old,action,now):
    if action not in actions(old):
        raise Conflict(STALE)
    if action.startswith('only:'):
        q = {k:v for k,v in old.items() if k not in ('offer','compare','fault')}
        return dict(q,only=True,note='只等 '+q['target'][0]+('，预计 '+stamp(q['reset'])+' 恢复。' if q.get('reset') else '，定时复查。'))
    current = probe(memory,old,now)
    if (not current.get('offer') or current['other']!=old['other'] or
            not current['instant'] and (old['instant'] or current['earlier']>old['earlier'])):
        if current.get('ready'):
            current['check'] = now
        return current
    at = current['earlier']
    target = current['other']
    picked = {k:v for k,v in current.items() if k not in
              ('offer','instant','earlier','other','compare','windows','unconfirmed','alternateWindows')}
    return dict(picked,target=target,selected=secrets.token_hex(10),reset=at,windows=current['alternateWindows'],
                check=at+5 if at else now,ready=not at,
                note='已选 '+target[0]+' · '+('等待恢复，预计 '+stamp(at)+'，到时复查并继续。' if at else '正在核对原任务。'))


def save_job(tasks,run,old,new):
    # Never rely on the model result as the execution binding. Update it and the occurrence together.
    with tasks.write() as sql:
        row = sql.execute("""select result from task_runs where id=? and generation=? and phase='quota'
                and exists(select 1 from task_plans p where p.id=task_runs.plan and not p.paused)""",
                (run['id'],run['generation'])).fetchone()
        if not row or json.loads(row[0])['quota']!=old:
            return False
        phase = 'queued' if new.get('ready') else 'blocked' if new.get('held') else 'quota'
        result = dict(json.loads(row[0]),quota=new,text=new['note'])
        retry = min(new['check'],new.get('compare',new['check'])) if phase=='quota' else 0
        sql.execute("""update task_runs set account=?,selection=?,phase=?,result=?,updated=?,retry=?,delivery=?
                   where id=?""",(new['target'],new.get('selected'),phase,pack(result),tasks.now(),retry,
                   'ready' if phase=='blocked' else None,run['id']))
        if not new.get('deferred'):
            record(sql,new,phase=='queued')
        return True


def choose_job(tasks,dialog,pid,action):
    with tasks.m.locked() as db:
        row = db.sql.execute("""select r.id,r.generation,r.result from task_runs r join task_plans p on p.id=r.plan
                 where p.dialog=? and p.id=? and not paused and r.phase='quota'""",(dialog,pid)).fetchone()
        if not row:
            raise Conflict(STALE)
        old = json.loads(row['result'])['quota']
    new = choose(tasks.m,old,action,tasks.now())
    if not save_job(tasks,row,old,new):
        raise Conflict(STALE)
    return new


_views = {}
_view_lock = threading.Lock()


def display(memory,spec,now):
    pair = pa.bindings(memory)
    if not pair:
        return []
    with _view_lock:
        pending = []
        for binding in pair.values():
            key = (memory.root,binding,spec)
            cached = _views.get(key)
            if not cached or not 0<=now-cached[0]<30:
                cached = now,POOLS[binding.slot].submit(pa.check,memory,binding,spec,now)
                _views[key] = cached
            pending.append(cached[1])
    rows = [future.result() for future in pending]
    if pa.bindings(memory)!=pair:
        raise Conflict('账号已变化，请刷新。')
    labels = dict(available='可用',exhausted='已耗尽',unknown='额度未读全',login='未登录',
                  stale='登录已变化',unsupported='不支持当前模型或档位')
    lines = []
    for report in rows:
        lines.append(report.binding.slot+' · '+labels[report.status])
        for window in report.windows:
            minutes = window['minutes']
            span = '%d 天'%(minutes//1440) if minutes%1440==0 else '%g 小时'%(minutes/60)
            at = window.get('reset_at')
            when = ' · '+stamp(at) if type(at) is int and now<at<now+366*86400 else ''
            lines.append('%s · 剩余 %g%%'%(span,100-window['used'])+when)
    return lines


def _memory(bridge,memory=None):
    if memory is not None:
        return memory
    history = getattr(bridge,'history',None)
    if history is not None and getattr(history,'memory',None) is not None:
        return history.memory
    personal = getattr(bridge,'personal',None)
    if personal is not None and getattr(getattr(personal,'history',None),'memory',None) is not None:
        return personal.history.memory
    from pathlib import Path
    from private_memory import Memory
    return Memory(Path.home()/'.agentsbot/brain')


def switch_all(bridge,slot,*,memory=None,source=None,thread=None):
    mem = _memory(bridge,memory)
    ref = pa.switch_all(mem,slot)
    restarts = getattr(bridge,'restarts',None)
    if restarts is None and source is not None:
        restarts = getattr(source,'restarts',None)
    if restarts is not None:
        info = restarts.switch_account(slot,ref,source=source,thread=thread)
    else:
        info = dict(queued=0,skipped=0,note=f'已将全站默认账号切到 {slot}，新会话立即生效。')
    return dict(active=slot,ref=ref,paired=True,**info)


def unbind_all(bridge,*,memory=None,source=None,thread=None,confirmed=False):
    if confirmed is not True:
        raise Conflict('请确认解绑账号 B。')
    mem = _memory(bridge,memory)
    pa.unbind(mem)
    restarts = getattr(bridge,'restarts',None)
    if restarts is None and source is not None:
        restarts = getattr(source,'restarts',None)
    if restarts is not None:
        info = restarts.switch_account(None,None,source=source,thread=thread)
    else:
        info = dict(queued=0,skipped=0,note='已解绑账号 B，恢复为单账号 A。')
    return dict(paired=False,active=None,**info)


def usage(bridge,session,bound,op='view',*,memory=None,slot=None,confirmed=False,on_update=None):
    import account_login
    import time
    from private_profiles import chosen
    mem = _memory(bridge,memory)
    if op=='add':
        return account_login.start(mem,on_update=on_update)
    if op=='status':
        return account_login.status()
    if op=='switch':
        return switch_all(bridge,slot,memory=mem)
    if op=='unbind':
        return unbind_all(bridge,memory=mem,confirmed=confirmed)
    if op!='view':
        raise Conflict('未知账号操作。')
    anchor = (bound or {}).get('anchor') or {}
    spec = (anchor['model']+':'+anchor['effort'] if anchor.get('model') and anchor.get('effort')
            else chosen(mem))
    now = int(bridge.clock()) if bridge and hasattr(bridge,'clock') else int(time.time())
    lines = display(mem,spec,now)
    active = pa.active_slot(mem) if lines else None
    current = (session or {}).get('account')
    if lines:
        if session:
            head = (f'全站默认账号 {active} · 当前执行账号 {current[0]}' if current
                    else f'全站默认账号 {active} · 当前终端尚未加载双账号，可一键切换或 /restart。')
        else:
            head = f'全站默认账号 {active}'
        lines.insert(0,head)
    rec = getattr(bridge,'recovery',None)
    card = rec.card(bound.copy()) if rec and hasattr(rec,'card') and bound and bound.get('quota') else None
    return dict(lines=lines,paired=bool(lines),active=active,current=current[0] if current else None,
                card=card,**account_login.status())
