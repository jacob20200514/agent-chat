"""Personal account inbox. It is independent of whether any tmux pane is online."""
import datetime
import json

from private_card import MemoryCard
from private_global import GLOBAL, UPGRADE, preview, run, submit
from private_memory import Conflict
from private_review import CST
import telegram_api
from telegram_format import escape
from topic_recovery import Refused


def describe(plan):
    p = plan['policy']
    scope = ('全部私人对话（含未来新增）' if p['mode']=='all' else '选定 %d 个对话' % len(p['selected']))
    dates = ' 至 '.join(plan['dates'])
    return (scope + '，排除 %d 个 · 定时%s\n' % (len(p['excluded']), '已开启' if p['enabled'] else '关闭')
            + ('补看旧档 · ' if plan['backfill'] else '') + dates
            + '\n本批 %d / 待处理 %d · 已过滤 %d · 缺口 %d\n' % (plan['count'], plan['total'], plan['skipped'], plan['missing'])
            + plan['model'] + ' 对照相关有效记忆，最多一次请求，可能消耗 Pi 额度；只生成建议。'
            + '定时为北京 21:30，每日最多 50 条、3 个建议。'
            + ('旧单话题定时仍生效，请先在原话题关闭。' if plan['legacy'] else '')
            + ('上次结果未确认，重试可能再次计费。' if plan['uncertain'] else ''))


def execute(bridge, body):
    memory = bridge.history.memory
    with memory.locked() as db:
        if db['format'] != 2:
            raise Conflict(UPGRADE)
    action = body.get('action', 'show')
    fields = body.get('policy')
    if fields is not None and not isinstance(fields,dict):
        raise Conflict('复盘范围不正确。')
    options = dict(history=bridge.history, fields=fields, backfill=body.get('backfill') is True)
    note = ''
    if action in ('edit','approve','reject','undo'):
        memory.decide(GLOBAL, action, body['id'], body.get('digest'), body.get('text'))
        note = {'edit':'已修订，请重新审核。', 'approve':'已批准。','reject':'已拒绝。','undo':'请核对撤销预览。'}[action]
    elif action in ('review','retry','discard','enable','disable'):
        note = run(memory,body.get('digest'),action,**options)
        if action in ('enable','disable'):
            options.update(fields=None,backfill=False)
    elif action != 'show':
        raise Conflict('不支持的操作。')
    plan = preview(memory,**options)
    view = memory.preview(GLOBAL)
    return dict(plan=plan, note=note, description=describe(plan), pending=view['pending'], recent=view['recent'])


def button_factory(bridge, thread, bound, msg):
    def button(label, action, **fields):
        return bridge.button(label, kind='inbox', action=action, source=thread, rev=(bound or {}).get('rev'),
                             run=(bound or {}).get('run'), message=msg, **fields)
    return button


def send_card(bridge, thread, bound, pending):
    msg = [None]
    card = MemoryCard(pending)
    card.show(bridge,thread,None,button_factory(bridge,thread,bound,msg),pending)
    msg[0] = card.message_id
    return msg[0]


def telegram(bridge, thread, bound, request):
    if not bridge.private or not bridge.verified.is_set():
        raise Refused('请使用已核验的私人助手。')
    memory = bridge.history.memory
    msg = [None]
    button = button_factory(bridge,thread,bound,msg)
    try:
        if 'card' in request:
            return request['card'].handle(memory,GLOBAL,request,bridge,thread,None,
                                         button_factory(bridge,thread,bound,request['message']))
        data = execute(bridge,request)
        if request.get('menu')=='memory' or request.get('action')=='undo':
            if data['pending']:
                send_card(bridge,thread,bound,data['pending'])
            recent = data['recent'][-3:]
            if recent or not data['pending']:
                msg[0] = bridge.say(thread, '跨话题待审 %d 条' % len(data['pending']),
                    buttons=[[button('预览撤销 · '+(c['after'] or '遗忘')[:20], 'undo',id=c['id'])] for c in recent]
                            + [[button('跨话题复盘','show')]])
            return
        p = data['plan']
        fields = dict(digest=p['digest'], backfill=p['backfill'], policy=p['policy'])
        actions = [[button('跨话题待审 %d' % len(data['pending']), 'show',menu='memory')]]
        if p['uncertain']:
            actions.append([button('核对后重试','retry',**fields),button('取消批次并关闭定时','discard',**fields)])
        else:
            actions.append([button('复盘一次','review',**fields),
                            button('仅看新增' if p['backfill'] else '预览补看历史','show',
                                   policy=p['policy'],backfill=not p['backfill'])])
        if p['policy']['enabled']:
            actions.append([button('关闭跨话题定时','disable',**fields)])
        elif not p['legacy'] and not p['uncertain'] and not p['backfill']:
            actions.append([button('开启定时 · 仅今后新增','enable',**fields)])
        label = '\n'.join(filter(None,[data['note'],data['description'],'指定对话或排除列表请在网页「跨话题复盘」设置。']))
        msg[0] = bridge.say(thread,escape(label),buttons=actions)
    except Conflict as exc:
        raise Refused(str(exc)) from None


def deliver(bridge):
    memory = bridge.history.memory
    now = int(memory.clock())
    with memory.locked() as db:
        outstanding = {p.get('batch') for p in db['pending'].values() if p['deadline']>now}
        for batch, in db.sql.execute("select batch from delivery where status in ('sending','unknown')"):
            if batch not in outstanding:
                db.sql.execute("update delivery set status='resolved' where batch=?",(batch,))
        if db.sql.in_transaction:
            memory.save(db)
        row = db.sql.execute("""select batch from delivery where status='ready' and last_try<=?
                                  order by rowid limit 1""",(now-30,)).fetchone()
        if not row:
            return
        batch = row[0]
        db.sql.execute("update delivery set status='sending',attempts=attempts+1,last_try=? where batch=?",(now,batch))
        memory.save(db)
    pending = [p for p in memory.preview(GLOBAL)['pending'] if p.get('batch')==batch]
    error = message = None
    try:
        if pending:
            message = send_card(bridge,None,None,pending)
        status = 'sent' if pending else 'resolved'
    except telegram_api.TelegramError as exc:
        # Bot API rejection is known non-delivery. Connection loss is ambiguous; never replay it blindly.
        error = exc.kind+':'+str(exc.status)
        status = 'ready' if exc.kind=='api' else 'unknown'
    with memory.locked() as db:
        db.sql.execute('update delivery set status=?,message=?,error=? where batch=?',(status,message,error,batch))
        memory.save(db)


def tick(bridge):
    memory = bridge.history.memory
    today = datetime.datetime.fromtimestamp(memory.clock(),CST)
    with memory.locked() as db:
        if db['format'] != 2:
            return
        job = db.sql.execute("select batch,payload from runs where status='validated'").fetchone()
        if job:
            # The model result is already durable. Only resume the local commit, not inference.
            try:
                submit(memory,db,job['batch'],json.loads(job['payload']))
            except Conflict:
                db.sql.rollback()
                # Leave it visible for a manual recheck/discard without blocking other deliveries.
                print('AgentsBot review: saved result needs source verification',flush=True)
        due = db['policy']['enabled'] and today.strftime('%H:%M')>='21:30' and db['last_global']<today.date().isoformat()
    deliver(bridge)
    if due:
        run(memory,None,'scheduled',history=bridge.history)
        deliver(bridge)
