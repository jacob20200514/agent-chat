"""One private skill centre. Both surfaces submit version-bound actions, never model instructions."""
import difflib
import json

from private_card import date
from private_index import ERRORS
from private_memory import Conflict
from private_skills import Skills, document, require
import skill_learning as learning
import skill_sources
from telegram_format import escape
from topic_recovery import Refused

KINDS = dict(read='读说明',script='脚本',search='同轮查库',source='同轮读原文')
RATINGS = {'good':'有效','bad':'无效','correction':'纠正','':'未评价'}
DECISIONS = dict(approve='批准启用',reject='拒绝',enable='启用',disable='停用',rollback='回退至此版')
HOME = dict(label='返回技能',body={})


def button(label, action, **fields):
    return dict(label=label,body=dict(action=action,**fields))


def card(title, text, buttons, **fields):
    return dict(title=title,text=text,buttons=buttons,**fields)


def page_buttons(action, offset, more, **fields):
    nav = []
    if offset:
        nav.append(button('上一页',action,offset=offset-6,**fields))
    if more:
        nav.append(button('下一页',action,offset=offset+6,**fields))
    return [nav] if nav else []


def listing(s, offset=0, note='', name=None, query=''):
    rows = s.list()
    matches = [r for r in rows if (r['name']==name if name else r['status']=='pending'
               or not r['origin'] and r['id']==r['current'])]
    if not name:
        matches.extend(sorted(s.sources(),key=lambda r:(r['kind']!='Pi 专属',r['name'])))
    matches = [r for r in matches if query.casefold() in (r['name']+' '+r['description']).casefold()]
    lines = [note,'点技能看原件和版本。公共技能按准版维护，候选不会自行生效。']
    buttons = []
    for r in matches[offset:offset+6]:
        if 'kind' in r:
            text = r['kind']+' · '+r['name']
            lines.append(text+'\n'+r['description'][:110])
            buttons.append([button(text,'source',name=r['name'])])
            continue
        label = ('待审' if r['status']=='pending' else '旧版' if r['current']!=r['id']
                 else r['origin'] or ('启用中' if r['enabled'] else '已停用'))
        label += ' · 话题'+r['owner'][:6] if r['owner'] else ' · 全局'
        text = f"{label} · {r['name']} · {r['id'][:6]}"
        lines.append(text+'\n'+r['description'][:110])
        buttons.append([button(text,'detail',id=r['id'])])
    buttons.extend(page_buttons('list',offset,offset+6<len(matches),name=name,query=query))
    buttons.append([button('发现经验','preview'),button('使用记录','events')]+
                   ([] if s.dialog else [button('运行记录','runs')]))
    if name or query or offset:
        buttons.append([HOME])
    return card('私人技能与公共库 · '+str(len(matches)),'\n\n'.join(filter(None,lines)),buttons,search=True)


def report_text(report):
    before, after = report['before'], report['after']
    lines = [report['model']+' · '+date(report['at'])+' · '+('通过' if report['passed'] else '未通过')]
    for label, value in [('原版',before),('候选',after)]:
        if value:
            lines.append(f"{label} {value['score']}/{len(report['cases'])} · {value['ms']} ms")
    for i,c in enumerate(report['cases']):
        lines.append('\n'+c['prompt']+' · 预期'+('使用' if c['use'] else '不使用')+
                     ' · 必含：'+'、'.join(c['must'])+' · 禁用：'+'、'.join(c['avoid']))
        for label, value in [('原版',before),('候选',after)]:
            if value:
                r = value['results'][i]
                lines.append(label+(' ✓ ' if r['passed'] else ' ✗ ')+('使用：' if r['use'] else '不使用：')+r['output'])
    return '\n'.join(lines)


def diff(old, v):
    def files(item):
        spec = item['spec']
        raw = skill_sources.document(item) if item['origin'] else document(spec)
        return {'SKILL.md':raw,**spec['files']}
    before = files(old) if old else {}
    after = files(v)
    output = []
    for path in sorted(before.keys() | after.keys()):
        output.extend(difflib.unified_diff(before.get(path,'').splitlines(),after.get(path,'').splitlines(),
                                           '原/'+path,'新/'+path,lineterm=''))
    return '\n'.join(output) or '正文与附件无变化。'


def detail(history, s, v, note=''):
    spec = v['spec']
    ref = dict(id=v['id'], stamp=v['stamp'])
    base = s.version(v['base']) if v['base'] else None
    pending = v['status']=='pending'
    current = v['id']==v['current']
    origin = v['origin']
    state = ('待审' if pending else '旧版' if not current else '原件' if origin
             else '已启用' if v['enabled'] else '已停用')
    state += ' · 话题'+v['owner'][:6] if v['owner'] else ' · 全局'
    lines = [note,state+' · '+v['id'][:8]+' · '+date(v['created'])]
    if origin:
        lines.append(origin['kind']+' · '+'\n'.join(origin['paths'])+'\n修改和回退直接更新这份说明，不替换配套脚本。')
    lines.extend([v['reason'],spec['description'],spec['body']])
    buttons = []
    if spec['files']:
        lines.append('附件：'+'、'.join(spec['files'])+'（验证不执行附件）')
    if v['evidence']:
        for e in v['evidence']:
            try:
                row = history.query(dict(**e,single=True),s.dialog)['items'][0]
                lines.append(row['date']+(' 本人：' if row['role']=='user' else ' 助手：')+row['text'])
            except Conflict:
                lines.append('原话尚未归档或已变化，无法核实。')
    if v['report']:
        lines.append(report_text(v['report']))
    elif spec['cases']:
        lines.append('待验证样例：\n'+'\n'.join(('应使用' if c['use'] else '不应使用')+' · '+c['prompt']+
                     ' · 必含：'+'、'.join(c['must'])+' · 禁用：'+'、'.join(c['avoid']) for c in spec['cases']))
    if current and v['owner']:
        buttons.append([button('提议全局使用','promote',**ref)])
    if current and spec['cases'] or pending and v['current']==v['base']:
        lines.append('无工具文字演练，按选择和输出词逐题核验，不代表真实任务成功。'
                     '使用 Pi 登录额度，对照共两次推理。')
    if pending:
        lines.append('变更对照：\n'+diff(base,v))
        if v['current']!=v['base']:
            lines.append('基线已变，请基于当前版本重新提议。')
        else:
            buttons.append([button('重新对照' if v['report'] else '运行对照','compare',**ref)])
            if v['report'] and v['report']['passed']:
                buttons.append([button(DECISIONS['approve'],'approve',**ref)])
        buttons.append([button('拒绝','reject',**ref)])
    else:
        if current and spec['cases']:
            buttons.append([button('验证本版','compare',**ref)])
        if origin:
            if not current:
                buttons.append([button('回退原件至此版','rollback',**ref)])
        else:
            action = ('disable' if v['enabled'] else 'enable') if current else 'rollback'
            buttons.append([button('本版使用记录','events',id=v['id']),button(DECISIONS[action],action,**ref)])
        if spec['files']:
            buttons.append([button('查看附件','files',id=v['id'])])
    buttons.append([button('全部版本','list',name=v['name']),HOME])
    result = card(v['name'],'\n\n'.join(filter(None,lines)),buttons)
    if current and origin:
        result['sourceEdit'] = dict(name=v['name'],base=v['id'],text=skill_sources.document(v),kind=origin['kind'])
    if pending and v['current']==v['base']:
        result['edit'] = dict(**ref,spec=spec)
    return result


def events(history, s, vid, offset, note):
    rows = s.events(vid,7,offset)
    lines = [note,'读取不等于执行；同轮查库仅表示读说明后调用过相关工具。工具正常不代表任务成功。']
    buttons = []
    for i,e in enumerate(rows[:6]):
        label = str(offset+i+1)+'. '+e['name']+' · '+e['version'][:6]+' · '+KINDS[e['kind']]
        line = (label+' · '+date(e['at'])+' · '+str(e['ms'])+' ms · '+('工具正常' if e['ok'] else '工具失败')
                +' · '+RATINGS[e['rating']]+' '+e['note'])
        if e['revision']:
            try:
                item = history.query(dict(ref=e['ref'],revision=e['revision'],single=True),s.dialog)['items'][0]
                line += '\n'+item['text'][:180]
            except Conflict:
                line += '\n原话暂不可用'
        lines.append(line)
        buttons.append([button(str(offset+i+1)+' · '+RATINGS[r],'rate',rating=r,event=e['id'],id=vid,
                               offset=offset) for r in ('good','bad','correction')])
    buttons.extend(page_buttons('events',offset,len(rows)>6,id=vid))
    buttons.append([HOME])
    return card('技能使用记录','\n\n'.join(filter(None,lines)),buttons)


def execute(history, body, dialog=None):
    s = Skills(history.memory,dialog)
    action = body.get('action','list')
    offset = body.get('offset',0)
    require(type(offset) is int and 0<=offset<=10000000,'页码无效。')
    query = body.get('query','')
    require(isinstance(query,str) and len(query)<=300,'请缩短关键词。')
    vid = body.get('id')
    note = ''
    if action=='find':
        if any(r['name']==query for r in s.sources()):
            return detail(history,s,s.source(query))
        if any(r['name']==query for r in s.list()):
            return listing(s,name=query)
        action = 'preview'
    if action=='list':
        return listing(s,offset,name=body.get('name'),query=query)
    if action=='source':
        return detail(history,s,s.source(body.get('name')))
    if action=='save-source':
        initial = s.version(body.get('base'))
        require(initial['origin'] and initial['name']==body.get('name'),'原件已变化。')
        edit = dict(oldText=skill_sources.document(initial),newText=body.get('text'))
        result = s.source(initial['name'],edits=[edit],base=initial['id'])
        return detail(history,s,result,'已保存并回读原件。')
    if action=='preview':
        data = learning.preview(history,s,query)
        rows = data['rows']
        lines = [data['note'],'只学习可复用方法。以下 %d 条私人历史、%d 条相关使用记录及已有技能说明会交给 %s，'
                 '使用 Pi 额度，最多一次推理，不自动启用。' % (len(rows),len(data['events']),learning.chosen(s.memory))]
        lines.extend(r['date']+(' 本人：' if r['role']=='user' else ' 助手：')+r['text'] for r in rows)
        lines.extend(e['name']+' · '+KINDS[e['kind']]+' · '+RATINGS[e['rating']]+' '+e['note'] for e in data['events'])
        buttons = [[HOME]]
        if any(r['role']=='user' for r in rows):
            buttons.insert(0,[button('提炼一次','learn',ticket=data['ticket'])])
        return card('学习预览','\n\n'.join(filter(None,lines)),buttons,search=True)
    if action=='learn':
        v = learning.discover(history,s,body.get('ticket'))
        if not v:
            return listing(s,note='本次没有找到值得提炼的新方法。')
        return detail(history,s,v,'已保存候选，尚未生效。')
    if action=='runs':
        with s.transaction() as db:
            runs = db.execute('select * from runs order by rowid desc limit 20').fetchall()
        lines = ['最近 20 次。中断或结果不明不自动重试，重新运行可能再次计费。']
        for r in runs:
            status = {'started':'运行中' if s.now()-r['started']<300 else '结果不明',
                      'done':'无候选' if r['result']=='none' else '已保存','failed':'失败 · '+str(r['result'])[:60]}[r['status']]
            lines.append(date(r['started'])+' · '+('提炼' if r['kind']=='learn' else '对照')+' · '+status)
        return card('技能运行记录','\n'.join(lines),[[HOME]])
    if action in ('rate','events'):
        if action=='rate':
            s.rate(body.get('event'),body.get('rating'),body.get('note',''))
            note = '已记录本人评价。'
        return events(history,s,vid,offset,note)
    if action in DECISIONS:
        s.decide(vid,body.get('stamp'),action)
        return listing(s,note='已'+DECISIONS[action]+'。')
    if action=='compare':
        return detail(history,s,learning.compare(s,vid,body.get('stamp')))
    v = s.version(vid)
    if action=='promote':
        require(v['owner'] and v['id']==v['current'] and v['stamp']==body.get('stamp'),'话题技能已变化。')
        evidence = [history.query(dict(**e,single=True))['items'][0] for e in v['evidence']]
        promoted = s.propose(v['spec'],'从话题提升为全局方法，确认不含私人资料后再批准。',evidence)
        return detail(history,s,promoted,'待验证和批准，原话题仍用本地版本。')
    if action=='detail' and v['origin']:
        s.source(v['name'])
        v = s.version(vid)
    if action=='edit':
        spec = body.get('spec')
        require(isinstance(spec,dict) and spec.get('name')==v['name'],'不能改名。')
        evidence = [history.query(dict(**e,single=True))['items'][0] for e in v['evidence']]
        v = s.propose(spec,'本人修订：'+v['reason'][:560],evidence,v['base'],replace=(vid,body.get('stamp')),owner=v['owner'])
    elif action=='files':
        return card('技能附件','\n\n'.join(k+'\n'+val for k,val in v['spec']['files'].items()),
                    [[button('返回版本','detail',id=vid)]])
    else:
        require(action=='detail','未知技能操作。')
    return detail(history,s,v)


def manage(bridge, body, dialog=None):
    require(bridge.private and bridge.verified.is_set() and not bridge.stopped.is_set(),'私人助手尚未核验。')
    try:
        data = execute(bridge.history,body,dialog)
        print('AgentsBot skills: success=1 actions=%d' % len(data['buttons']),flush=True)
        return data
    except Conflict:
        raise
    except ERRORS as exc:
        raise Conflict('技能操作失败：'+type(exc).__name__+'，请刷新核对。') from None


class Card:
    def __init__(self, bridge, thread, bound):
        self.bridge, self.thread = bridge, thread
        self.rev = (bound or {}).get('rev')
        self.dialog = ((bound or {}).get('anchor') or {}).get('dialog')
        if bound and bound.get('phase')=='active':
            self.dialog = bridge.current(bound)['dialog']
        if thread and not self.dialog:
            raise Refused('请先进入可核实的私人话题。')
        self.serial = 0
        self.message_id = None

    def render(self, body):
        b = self.bridge
        page = body.get('page',0)
        if 'page' not in body:
            if body.get('action') in ('learn','compare'):
                b.edit(self.message_id,'正在处理，结果会保存在私人技能中…')
            try:
                self.data = manage(b,body,self.dialog)
            except Conflict as exc:
                self.data = card('私人技能',str(exc),[[HOME]])
        self.serial += 1
        text = self.data['text']
        pages = [text[i:i+1650] for i in range(0,len(text),1650)] or ['']
        buttons = self.data['buttons'][:]
        if len(pages)>1:
            nav = []
            for i,label in ((page-1,'上页'),(page+1,'下页')):
                if 0<=i<len(pages):
                    nav.append(dict(label=label,body=dict(page=i)))
            buttons.insert(0,nav)
        lines = self.data['title']+(' · %d/%d'%(page+1,len(pages)) if len(pages)>1 else '')+'\n'+pages[page]
        if self.data.get('edit'):
            lines += '\n在网页「更多 → 私人技能与公共库」可修订候选。'
        buttons = [[b.button(item['label'],kind='skills',card=self,rev=self.rev,version=self.serial,body=item['body'])
                    for item in row if item['body'].get('rating')!='correction'] for row in buttons]
        if self.message_id:
            b.edit(self.message_id,escape(lines),buttons)
        else:
            self.message_id = b.say(self.thread,escape(lines),buttons=buttons)
