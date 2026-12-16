import os
"""Incident detection outside the private ledger, so a broken ledger can still report."""
import json
from pathlib import Path
import subprocess
import sys

from private_memory import Memory
from private_skills import Skills
from private_index import ERRORS


def enqueue(event, phase, elapsed):
    # The local durable queue owns independent email / Telegram retries and receipts.
    label = '恢复' if phase == 'ok' else '故障'
    feature = event.get('feature','私人记忆与归档')
    message = 'AgentsBot %s%s · 持续 %d 秒 · 最后错误 %s' % (feature, label, elapsed, event['code'])
    queue_alert('AgentsBot · ' + label,message,'agentsbot:%s:%d:%s' % (event.get('key','brain'),event['since'],phase))


def queue_alert(subject,message,key):
    notifier = Path(os.environ.get('AGENT_CHAT_ALERT_CLI') or Path(sys.executable).with_name('agent-chat-notify'))
    result = subprocess.run([notifier, '--subject', subject, '--message', message,
                             '--idempotency-key', key,
                             '--wait-seconds', '0'], capture_output=True, text=True, timeout=8)
    receipt = json.loads(result.stdout)
    if receipt.get('status') not in ('queued', 'sent', 'partial') or not receipt.get('request_id'):
        raise OSError('alert queue did not confirm')
    return receipt['request_id']


def inspect(bridge, notify=enqueue):
    memory = Memory(bridge.home / '.agentsbot' / 'brain')
    now = int(bridge.clock())
    global_error = delivery_error = None
    available = False
    try:
        with memory.locked() as db:
            memory.active(db)
            if db['format']==2:
                available = True
                held = db.sql.execute("select status from runs where status='uncertain' or "
                    "(status in ('started','validated') and since<?) limit 1", (now-180,)).fetchone()
                global_error = 'Review:'+held[0] if held else None
                failed = db.sql.execute("select coalesce(error,status) from delivery where status='unknown' "
                     "or (status='sending' and last_try<?) or (status='ready' and attempts>0) limit 1",
                     (now-90,)).fetchone()
                delivery_error = failed[0] if failed else None
            problem = next(iter(db['archive_errors'].values()), None)
            if not problem:
                problem = next((state.get('problem') or 'ReviewInterrupted' for state in db['reviews'].values()
                                if state.get('problem') or state.get('reserved') and now - state['since'] > 180), None)
    except (KeyError, ValueError, TypeError, OSError) as exc:
        problem = type(exc).__name__
    check(bridge, notify, now, 'brain', '私人记忆与归档', problem)
    if available:
        check(bridge,notify,now,'review','跨话题复盘',global_error)
        check(bridge,notify,now,'inbox','待审卡投递',delivery_error)
    history = getattr(bridge,'history',None)
    if history:
        skill_error = None
        if memory.index.exists():
            try:
                Skills(memory).catalog()
                fault = memory.root/'usage'/'skill-record-error'
                if fault.exists():
                    skill_error = json.loads(fault.read_text())['code']
            except ERRORS as exc:
                skill_error = type(exc).__name__
        check(bridge,notify,now,'jobs','私人后台工作与投递',getattr(bridge,'jobs_problem',None))
        check(bridge,notify,now,'skills','私人技能账本与发布文件',skill_error)
        check(bridge,notify,now,'search','私人历史索引',history.index.problem)
        check(bridge,notify,now,'knowledge','私人经验库索引',history.knowledge.problem)
        if history.vectors:
            check(bridge,notify,now,'vectors','本地语义检索',history.vectors.problem)


def check(bridge, notify, now, key, feature, problem):
    field = key+'_incident'
    incident = bridge.state.get(field)
    if not problem and not incident:
        return
    if not incident:
        incident = dict(since=now, sent=False, key=key, feature=feature)
    if problem:
        incident = dict(incident, code=problem)
        if not incident['sent'] and now - incident['since'] >= 60:
            notify(incident, 'down', now - incident['since'])
            incident['sent'] = True
    elif incident['sent']:
        notify(incident, 'ok', now - incident['since'])
    with bridge.lock:
        if problem:
            bridge.state[field] = incident
        else:
            bridge.state.pop(field, None)
        bridge.persist()
