"""Shared self-service actions. Only the verified UI gets formal decision operations."""
import json

import agent_restart
import account_handoff
import private_profiles as profiles
import telegram_api
from private_index import DIALOG
from private_learning import candidates, decide
from private_memory import Conflict, digest
from private_state import pack
from private_skills import require, Skills
from task_runtime import Tasks, Runtime, FAILED
from telegram_format import escape
from topic_recovery import Refused

STATUS = dict(quota='等待额度',claimed='准备中',queued='排队中',running='运行中',stopping='停止中',stopped='已停止',
              done='已完成',skipped='无新增',saving='正在保存',unknown='待核实',blocked='需处理')


def overview(m,dialog):
    q = Tasks(m)
    rows = q.list(dialog) if q.prepare(False) else []
    jobs = []
    for p in rows:
        spec = p['spec']
        if spec['mode']=='idle':
            if p['phase'] not in ('unknown','blocked','quota'):
                continue
        result = p['result'] or {}
        choices = account_handoff.actions(result.get('quota',{})) if p['phase']=='quota' and not p['paused'] else {}
        calls = result.get('calls',[])
        counts = [(c.get('usage') or {}).get('totalTokens') for c in calls]
        jobs.append(dict(id=p['id'],choices=choices,goal=spec['goal'],phase=p['phase'],paused=bool(p['paused']),
             status=result['text'] if p['phase']=='quota' else STATUS.get(p['phase'],'等待触发'),model=p['model'],due=p['due'],delivery=p['delivery'],
             scheduled=bool(p['due'] or p['cursor']),error=p['error'],text=result.get('text',''),
             calls=len(calls) if calls else None,usage=sum(counts) if counts and None not in counts else None))
    return dict(jobs=jobs,**q.learning(dialog),profiles=profiles.view(m))


def execute(m,dialog,body,*,ui=False,nonce=None):
    require(dialog and DIALOG.fullmatch(dialog),'私人话题身份不可用。')
    op = body.get('op','list')
    q = Tasks(m)
    if op=='profile':
        updated = profiles.change(m,body)
        if not ui:
            return dict(profiles=updated)
        op = 'list'
    if op=='profiles':
        return dict(profiles=profiles.view(m))
    if op=='create' and nonce:
        q.prepare()
        return dict(id=q.add(dialog,nonce,body),note='工作单已保存。不会阻塞前台聊天。')
    if op in ('stop','pause','resume'):
        require(q.prepare(False),'没有工作单。')
        q.control(dialog,body.get('id'),op)
    elif ui and op=='handoff':
        account_handoff.choose_job(q,dialog,body.get('id'),body.get('choice'))
    elif ui and op in ('idle','inherit'):
        q.prepare()
        require(op=='inherit' or type(body.get('enabled')) is bool,'请明确选择开关。')
        q.housekeeping(dialog,None if op=='inherit' else body['enabled'])
    elif op=='learning' and (ui or nonce):
        q.prepare()
        if not ui:
            require('enabled' not in body,'开关请在界面设置。')
        q.configure(body)
    elif ui and op in ('approve','reject'):
        decide(m,dialog,body['card'],op)
    elif op!='list':
        raise Conflict('未知操作。')
    data = overview(m,dialog)
    if ui:
        data['card'] = candidates(m,dialog)
        data['advice'] = Skills(m).regressions(dialog)
    else:
        data['jobs'] = [j for j in data['jobs'] if not body.get('id') or j['id']==body['id']][:12]
        for j in data['jobs']:
            j.pop('choices',None)
            j['text'] = j['text'][:1200]
    return data


def route(bridge,dialog):
    with bridge.lock:
        found = [(int(k),v) for k,v in bridge.state['topics'].items()
                 if not v.get('closed') and (v.get('anchor') or {}).get('dialog')==dialog]
    if len(found)==1:
        return found[0]
    return None,None


def busy(bridge,dialog):
    thread,t = route(bridge,dialog)
    if not t or t['phase']=='offline':
        return False
    if t['phase']!='active' or bridge.has_pending(thread):
        return True
    try:
        with bridge.session_lock(t['session']):
            return (bridge.topic(thread) is not t or bridge.has_pending(thread) or
                    agent_restart.idle(bridge,t) is not None)
    except (Refused,*FAILED):
        return True


def compact_ok(bridge,dialog,fields):
    if not bridge.private or not bridge.verified.is_set() or bridge.stopped.is_set():
        return False
    thread,t = route(bridge,dialog)
    if not t or t['phase']!='active':
        return False
    anchor = t.get('anchor') or {}
    if anchor.get('id')!=fields.get('native') or anchor.get('leaf')!=fields.get('leaf'):
        return False
    q = Tasks(bridge.history.memory)
    return bool(q.prepare(False) and any(p['spec']['mode']=='idle' and not p['paused']
                for p in q.list(dialog)) and not busy(bridge,dialog))


def waiting_jobs(bridge):
    tasks = getattr(bridge,'quota_jobs',None)
    if not tasks:
        return
    with tasks.m.locked() as db:
        jobs = db.sql.execute("""select p.id,p.dialog,p.spec,r.result from task_runs r join task_plans p
                on p.id=r.plan where r.phase='quota' and not p.paused""").fetchall()
    for pid,dialog,spec,result in jobs:
        q = json.loads(result)['quota']
        if not q.get('target'):
            continue
        thread,t = route(bridge,dialog)
        if t and t['phase'] in ('active','offline'):
            card = dict(id='job:'+digest([thread,dialog,pid,q['key'],q.get('selected'),q.get('only')])[:32],
                        waiting=q['target'][0],
                        title=t['title']+' · '+json.loads(spec)['goal'][:64],note=q['note'],
                        reset=q.get('reset'),actions=account_handoff.actions(q))
            card['actions']['cancel_timer'] = '取消自动继续'
            yield card,pid,dialog,q


def waiting_cards(bridge):
    # Link previews may only read existing state, never refresh providers or execute an action.
    return ([c for c in bridge.recovery.cards() if c.get('waiting')]+
            [card for card,_,_,_ in waiting_jobs(bridge)])


def job_action(bridge,ident,action):
    for card,pid,dialog,old in waiting_jobs(bridge):
        if ident==card['id'] and action in card['actions']:
            try:
                if action=='cancel_timer':
                    bridge.quota_jobs.control(dialog,pid,'stop',waiting=old)
                    return {}
                q = account_handoff.choose_job(bridge.quota_jobs,dialog,pid,action)
            except Conflict as exc:
                raise Refused(str(exc)) from None
            latest = next((c for c,p,d,v in waiting_jobs(bridge)
                           if p==pid and d==dialog and v['key']==old['key']),None)
            if latest:
                return dict(card=latest)
            if q.get('ready'):
                return dict(card=dict(card,waiting=q['target'][0],note=q['target'][0]+' 额度可用，已重新排队。',
                                      reset=None,actions={}))
            raise Refused(account_handoff.STALE)
    raise Refused(account_handoff.STALE)


def job_button(thread,dialog,pid,action,label):
    return dict(text=label,callback_data='qj:'+digest([thread,dialog,pid,action])[:32])


def job_callback(bridge,thread,data):
    bound = bridge.topic(thread) or {}
    dialog = (bound.get('anchor') or {}).get('dialog')
    if not dialog or bound.get('closed') or bound.get('phase') not in ('active','offline'):
        return
    for p in Tasks(bridge.history.memory).list(dialog):
        if p['phase']!='quota' or p['paused']:
            continue
        for action,label in account_handoff.actions(p['result']['quota']).items():
            if job_button(thread,dialog,p['id'],action,label)['callback_data']==data:
                return bridge.clock(),dict(kind='tasks',source=thread,dialog=dialog,rev=bound['rev'],
                       body=dict(op='handoff',id=p['id'],choice=action))


def present_job(bridge,tasks,dialog,pid,q):
    thread,t = route(bridge,dialog)
    if not t or t['phase'] not in ('active','offline'):
        return
    buttons = [[job_button(thread,dialog,pid,action,label)] for action,label in account_handoff.actions(q).items()]
    if not buttons:
        return
    # Claim the card before external delivery. A lost receipt leaves /tasks available, never replays work.
    with tasks.write() as sql:
        marker = 'job_card:'+pid
        old = sql.execute('select value from settings where name=?',(marker,)).fetchone()
        stamp = [thread,q['offer']]
        if old and old[0]==pack(stamp):
            return
        row = sql.execute("""select p.spec from task_runs r join task_plans p on p.id=r.plan
                  where plan=? and generation=? and phase='quota' and not paused
                  and json_extract(result,'$.quota.offer')=?""",(pid,q['key'],q['offer'])).fetchone()
        if not row:
            return
        sql.execute('insert or replace into settings values(?,?)',(marker,pack(stamp)))
    try:
        bridge.say(thread,escape('后台工作单 · '+json.loads(row[0])['goal'][:64]+'\n'+q['note']),buttons=buttons)
    except telegram_api.TelegramError as exc:
        print('AgentsBot quota: job_card_error='+exc.kind,flush=True)


def menu(b,thread,dialog,body=None,message=None):
    require(b.private and b.verified.is_set() and not b.stopped.is_set(),'私人助手尚未就绪。')
    data = execute(b.history.memory,dialog,body or {},ui=True)
    state = data['profiles']
    policy = data['learning']
    text = ['后台与模型 · 本话题','日常 '+state['daily']+' · 轻量 '+(state['light'] or '跟随日常'),
            '按需进化：'+('开' if data['idle'] else '关')+('（单独设置）' if data['override'] else '（跟随默认）'),
            '空闲 %d 分钟 · 最短间隔 %d 分钟。可直接让助手改。仅命中才用额度提炼，正式变更待你批准。'%
            (policy['idleMinutes'],policy['gapMinutes'])]
    buttons = []
    bound = b.topic(thread)
    def btn(label,**fields):
        return b.button(label,kind='tasks',source=thread,dialog=dialog,rev=(bound or {}).get('rev'),body=fields)
    for advice in data['advice'][:2]:
        text.append(advice['name']+' · '+advice['reason'][:80]+'。可在 /skills 对照并回退至 '+advice['base'][:8]+'，未自动回退。')
    card = data['card']
    items = card['items']
    if items:
        text.append('待本人决定（技能详见 /skills，记忆可在网页修订）')
        for i,item in enumerate(items[:5],1):
            label = '全局' if not item['owner'] else '本话题'
            text.append('%d. %s · %s\n%s'%(i,label,item['text'][:170],item['reason'][:72]))
            single = dict(dialog=dialog,items=[item])
            buttons.append(([btn('批准 '+str(i),op='approve',card=single)] if item['ready'] else [])+
                           [btn('拒绝 '+str(i),op='reject',card=single)])
        if len(items)>5:
            text.append('还有 %d 条，请处理本页后继续。'%(len(items)-5))
        elif len(items)>1:
            buttons.insert(0,([btn('全部批准',op='approve',card=card)] if all(x['ready'] for x in items) else [])+
                           [btn('全部拒绝',op='reject',card=card)])
    for i,j in enumerate(data['jobs'][:4],1):
        text.append('%d · %s%s · %s'%(i,'已暂停 · ' if j['paused'] else '',j['status'],j['goal'][:64]))
        for action,label in j['choices'].items():
            buttons.append([job_button(thread,dialog,j['id'],action,label+' · '+str(i))])
        ops = []
        if j['scheduled']:
            ops.append(btn(('恢复 ' if j['paused'] else '暂停 ')+str(i),op='resume' if j['paused'] else 'pause',id=j['id']))
        if j['phase'] in ('queued','claimed','running','quota'):
            ops.append(btn('停止本次 '+str(i),op='stop',id=j['id']))
        if ops:
            buttons.append(ops)
    if len(data['jobs'])>4:
        text.append('更多任务与结果请看网页「记忆 → 后台与模型」。')
    buttons.append([btn('刷新',op='list'),btn('关闭本话题进化' if data['idle'] else '开启本话题进化',
                        op='idle',enabled=not data['idle'])])
    if data['override']:
        buttons.append([btn('恢复跟随默认',op='inherit')])
    content = escape('\n'.join(text))
    if message:
        return b.edit(message,content,buttons)
    return b.say(thread,content,buttons=buttons)


def deliver(b,q):
    run = q.outgoing()
    if not run:
        return
    dialog = run['dialog']
    thread,t = route(b,dialog)
    try:
        if not t:
            message = b.say(None,'有一项私人后台工作需要查看。请从 /sessions 打开原对话，再看 /tasks。')
        elif run['spec']['mode']=='idle' and run['phase']=='done':
            message = menu(b,thread,dialog)
        else:
            text = (run['result'] or {}).get('text') or '上次执行中断，结果未确认，没有自动重做。'
            if len(text)>1560:
                text = text[:1560]+'…\n完整结果见网页「记忆 → 后台与模型」。'
            title = STATUS[run['phase']]+' · '+run['spec']['goal'][:80]
            message = b.say(thread,escape(title+'\n'+text))
    except telegram_api.TelegramError as exc:
        q.receipt(run,'ready' if exc.kind=='api' else 'unknown',error=exc.kind+':'+str(exc.status),
                  delay=max(30,exc.retry_after or 0))
        return
    except FAILED as exc:
        q.receipt(run,'unknown',error=type(exc).__name__)
        raise
    q.receipt(run,'sent',message)
    print('AgentsBot jobs: delivered=1',flush=True)


def serve(bridge):
    q = Tasks(bridge.history.memory)
    runtime = Runtime(q,busy=lambda d:busy(bridge,d))
    initialized = False
    enrolled = set()
    while not bridge.stopped.is_set():
        try:
            with bridge.lock:
                dialogs = {(t.get('anchor') or {}).get('dialog') for t in bridge.state['topics'].values()
                           if not t.get('closed') and t['phase'] in ('active','offline')}
            new = {d for d in dialogs-enrolled if d and DIALOG.fullmatch(d)}
            if new and q.enroll(new):
                enrolled.update(new)
            if not initialized and q.prepare(False):
                q.prepare()
                q.recover()
                bridge.quota_jobs = q
                initialized = True
            if initialized:
                runtime.step()
                deliver(bridge,q)
                with q.m.locked() as db:
                    fault = db.sql.execute("""select error from task_runs where delivery in ('ready','unknown')
                        and error is not null limit 1""").fetchone()
                bridge.jobs_problem = fault[0] if fault else None
            else:
                bridge.jobs_problem = None
            if not getattr(bridge,'jobs_checked',False):
                bridge.jobs_checked = True
                print('AgentsBot jobs: ledger_checked=1 initialized=%d'%initialized,flush=True)
        except FAILED as exc:
            bridge.jobs_problem = type(exc).__name__
            print('AgentsBot jobs: scheduler='+bridge.jobs_problem,flush=True)
        bridge.stopped.wait(3)
