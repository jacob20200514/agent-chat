"""Coalesce durable quota notifications across private dialogs and occurrences, not their actions."""
import json
import secrets

import private_accounts as pa
import quota_resume


def record(sql,q,resumed=False,uncertain=False):
    name = 'handoff:'+q['source']
    row = sql.execute('select value from settings where name=?',(name,)).fetchone()
    event = json.loads(row[0]) if row else dict(id=secrets.token_hex(12),items={},sent={},pending={})
    stage = ('uncertain' if uncertain else 'resume:'+q['target'] if resumed else
             'held' if q.get('held') else 'offer' if q.get('offer') else 'wait')
    if q.get('selected') and not resumed and not uncertain and not q.get('held'):
        stage = 'selected'
    event['items'][q['key']] = stage
    if stage=='offer':
        event['pending'].pop('wait',None)
    if stage=='wait' and ('offer' in event['sent'] or 'offer' in event['pending']):
        stage = None
    if stage and stage not in event['sent'] and stage!='selected':
        note = q['note']
        if resumed:
            note = q['target'][0]+' 额度可用，已提交继续或重新排队，任务尚待完成。'
        if uncertain:
            note = q['target'][0]+' 续跑提交未确认，未重发，请核对原话题。'
        event['pending'][stage] = note
    pa.set_value(sql,name,event)


def telegram(subject,message,key):
    import os
    from private_health import queue_alert
    if not os.environ.get('AGENT_CHAT_ALERT_CLI'):
        raise OSError('alert queue not configured')
    return queue_alert(subject,message,key)


def fault(event,phase,elapsed):
    return telegram('助手 · 双账号查额','查额%s · 持续 %d 秒 · 最后错误 %s'%(
        '恢复' if phase=='ok' else '失败',elapsed,event['code']),
        'agentsbot:usage:%s:%s:%s'%(event['key'],event['since'],phase))


def flush(b,tasks):
    from private_health import check
    with b.lock:
        active = [t['quota'] for t in b.state['topics'].values() if t.get('quota') and not t.get('closed')]
    with tasks.m.locked() as db:
        jobs = [(r[0],r[1],json.loads(r[2])['quota']) for r in db.sql.execute(
            "select dialog,plan,result from task_runs join task_plans p on p.id=plan where phase='quota' and not paused")]
        active += [q for _,_,q in jobs]
        events = {k:v for k,v in db.items() if k.startswith('handoff:')}
    live = {q['key']:q for q in active if q.get('target') and not q.get('held')}
    from private_controls import present_job
    for dialog,pid,q in jobs:
        if q.get('offer'):
            present_job(b,tasks,dialog,pid,q)
    for slot in 'AB':
        failed = next((q['fault'] for q in live.values() if q.get('fault') and
                       (q['target'][0]==slot)!=(q['fault']=='alternate')),None)
        try:
            check(b,fault,int(b.clock()),'account_'+slot,'查额 '+slot,failed)
        except (OSError,ValueError,RuntimeError) as exc:
            # The incident keeps its original key. Don't block the normal outbox on a broken fault channel.
            print('AgentsBot quota: incident_queue_error='+type(exc).__name__,flush=True)
    link = None
    for name,event in events.items():
        items = event['items']
        remaining = set(items)&live.keys()
        sent = {}
        for stage,note in event['pending'].items():
            affected = [k for k,v in items.items() if v==stage]
            if stage in ('offer','wait'):
                affected = [k for k in affected if k in live and not live[k].get('selected')
                            and (stage!='offer' or live[k].get('offer'))]
                if affected:
                    note = live[affected[0]]['note']
            if not affected:
                continue
            key = event['id']+':'+stage
            text = note+' 涉及 %d 项。'%len(affected)
            if stage in ('wait','offer'):
                from telegram_bridge import agy_web_url
                if link is None:
                    link = agy_web_url(b.host.PORT) or ''
                text += ' 查看待续任务：'+(link+'#quota · ' if link else '')+'原话题 /usage 或 /tasks。'
            sent[stage] = quota_resume.notify('助手',key,text)
        if event['pending'] or not remaining:
            with tasks.write() as sql:
                row = sql.execute('select value from settings where name=?',(name,)).fetchone()
                if not row or json.loads(row[0])!=event:
                    continue
                if remaining:
                    event['pending'].clear()
                    event['sent'].update(sent)
                    pa.set_value(sql,name,event)
                else:
                    sql.execute('delete from settings where name=?',(name,))
