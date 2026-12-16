"""Shared, explicit management actions. Not imported by the Pi extension."""
from private_card import MemoryCard, date
from private_memory import Conflict, Memory
import private_review


def brain(home):
    return Memory(home / '.agentsbot' / 'brain')


def execute(home, session, request):
    memory = brain(home)
    dialog = session['dialog']
    action = request.get('action', 'show')
    note = ''
    if action=='tasks':
        from private_controls import execute as controls
        return controls(memory,dialog,request,ui=True)
    if action == 'propose':
        memory.propose(dialog, '本人 · 网页', request.get('scope'), request.get('text'),
                       request.get('target', ''), user=True, owner='' if request.get('share') else
                       dialog if request.get('local') else None)
        note = '已生成预览，批准后生效。'
    elif action in ('edit', 'approve', 'reject', 'undo'):
        memory.decide(dialog, action, request['id'], request.get('digest'), request.get('text'))
        note = dict(approve='已批准，下次普通模型请求生效。', reject='已拒绝。',
                    edit='请重新审核修改后的内容。', undo='已生成撤销预览，请确认。')[action]
    elif action in ('review', 'retry', 'enable', 'disable'):
        note = private_review.review(memory, dialog, action, request.get('digest'))
    elif action != 'show':
        raise Conflict('不支持的操作。')
    return dict(**memory.preview(dialog), review=private_review.preview(memory, dialog), note=note)


def telegram(bridge, thread, bound, request, *, pending_only=False):
    from telegram_format import escape
    from topic_recovery import Refused
    if not bridge.private or not bound or bound.get('phase') != 'active':
        raise Refused('请先进入私人助手话题。')
    session = bridge.current(bound)

    def button(label, action, **extra):
        return bridge.button(label, kind='memory', source=thread, rev=request['rev'], session=session['name'],
                             run=session['run'], action=action, **extra)

    with bridge.session_lock(session['name']):
        current = bridge.current(bound)
        if (request.get('rev') != bound['rev'] or current.get('run') != session['run']
                or request.get('run', session['run']) != session['run']
                or not current.get('private') or request.get('source') != thread):
            raise Refused('会话已变更，请重新打开。')
        try:
            memory = brain(bridge.home)
            if 'card' in request:
                return request['card'].handle(memory, current['dialog'], request, bridge, thread, bound, button)
            undo = request.get('action') == 'undo'
            if pending_only or undo:
                dialog = current['dialog']
                if undo:
                    proposal = memory.decide(dialog, 'undo', request['id'], None)
                pending = memory.preview(dialog)['pending']
                if undo:
                    fresh = [p for p in pending if p['id'] == proposal]
                else:
                    fresh = [p for p in pending if not p.get('batch') and p['id'] not in bound.get('offered', ())]
                if fresh:
                    MemoryCard(fresh, undo=undo).show(bridge, thread, bound, button, pending)
                return
            data = execute(bridge.home, current, request)
        except Conflict as exc:
            raise Refused(str(exc)) from None

    if data['note']:
        bridge.notice(thread, data['note'])
    if request.get('menu') == 'review':
        state = data['review']
        auto = state['automatic'] == session['dialog']
        actions = [button('确认重试（可能再次计费）' if state['uncertain'] else '确认复盘',
                          'retry' if state['uncertain'] else 'review', digest=state['digest'], menu='review')]
        if not state['automatic'] or auto:
            actions.append(button('关闭自动' if auto else '开启自动', 'disable' if auto else 'enable',
                                  digest=state['digest'], menu='review'))
        problem = '上次处理未确认，请核对后再试。' if state['problem'] or state['uncertain'] else ''
        bridge.say(thread, f"仅本私人对话 · 新增 {state['count']} 条，已过滤 {state['skipped']} 条。"
                   f"使用 {state['model']} 的 Pi 登录额度，可能产生费用。只提议，不自动写入。"
                   f"\n自动：{'已开启' if auto else '关闭'}（北京时间 21:30，每日最多 50 条，最多 3 条建议）。"
                   + problem, buttons=[actions])
        if request.get('action') in (None, 'show'):
            return
    if request.get('menu') != 'review':
        used = data['used']
        lines = [f"{'✓ ' if i['id'] in used.get('ids', []) else ''}{i['scope']} · {i['source']} · {date(i['expires'])}\n{i['text']}"
                 for i in data['active']]
        bridge.notice(thread, '✓ 最近一次请求实际带入。' + ('已达加载上限，请整理。' if used.get('limited') else '')
                      + '修改内容或新增条目请在网页「记忆」操作。\n\n' + '\n\n'.join(lines))
        recent = data['recent'][-3:]
        if recent:
            labels = [f"{i}. {c['scope']}：{(c['after'] or '已遗忘')[:96]}" for i, c in enumerate(recent, 1)]
            bridge.say(thread, '最近变更\n' + escape('\n'.join(labels)),
                       buttons=[[button(f'预览撤销 {i}', 'undo', id=c['id'])] for i, c in enumerate(recent, 1)])
    if data['review'].get('global_available'):
        bridge.say(thread,'私人助手 · 跨话题',buttons=[[
            button('跨话题复盘', 'global-review'),button('全局待审', 'global-memory')]])
    pending = data['pending']
    if pending:
        MemoryCard(pending).show(bridge, thread, bound, button, pending)
