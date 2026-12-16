"""Source-balanced private retrieval. Read receipts stay bound to a source and revision."""
from contextlib import ExitStack
from itertools import zip_longest

from private_history import BASE, FIELDS, coverage, exact
from private_index import ERRORS, fold
from private_memory import Conflict, digest
from private_vectors import FAILURES

LABELS = {'memory':'有效记忆', 'history':'对话', 'knowledge':'经验库'}
WHERE = {'memory':"d.source='@memory'", 'history':"d.source!='@memory'", 'knowledge':'1'}


def visible(source, dialog):
    where = WHERE[source]
    if dialog and source=='memory':
        return where+" and d.ref in (select ref from memory_scope where owner in ('',?))", [dialog]
    if dialog and source=='history':
        return where+' and s.dialog=?', [dialog]
    return where, []


def candidates(history, db, source, words, mode, vector, status, dialog):
    where, args = visible(source, dialog)
    clause, params = exact(words)
    limit = ' limit 60' if mode=='hybrid' else ''
    hits = [r[0] for r in db.execute('select d.id'+BASE+where+clause+
                                    ' order by d.at desc,d.ref'+limit, args+params)]
    if mode == 'exact':
        return [(key, '精确') for key in hits]
    semantic = []
    if vector is not None:
        try:
            ranked, total, ready = history.rank(db,where,args,vector)
            # On this collection unrelated long passages reached .551 (chat cutoff .50).
            cutoff = .58 if source=='knowledge' else .50
            semantic = [k for score,k in ranked if score>=cutoff]
            status.update(total=total, vectors=ready)
        except FAILURES as exc:
            history.vectors.problem = type(exc).__name__
    signals = []
    if source=='knowledge':
        hints = history.knowledge.hints(words)
        if hints:
            # One vote per card, not per piece of a long article.
            signals = [i for _,i in sorted(
                ((hints[r[1].split(':')[1]],r[0]) for r in db.execute(
                    "select id,ref from documents where ref like '%:0' order by ref")
                 if r[1].split(':')[1] in hints), key=lambda x:-x[0])[:30]]
    scores, labels = {}, {}
    for ids, weight, label in ((hits,1.3,'精确'),(signals,1.2,'目录匹配'),(semantic,1,'相近')):
        for rank,key in enumerate(ids):
            scores[key] = scores.get(key,0)+weight/(8+rank)
            labels.setdefault(key,label)
    return [(k,labels[k]) for k in sorted(scores,key=scores.get,reverse=True)]


def item(history, source, row, match):
    if source=='history':
        return dict(history.archive_items([dict(row,match=match)],'hybrid')[0],corpus=source)
    if source=='memory':
        # An approved version can expire or be withdrawn while a query runs.
        with history.memory.locked() as db:
            live = db['active'].get(row['ref'].partition(':')[2])
            if (not live or live['version']!=row['revision'] or
                    live['expires'] and live['expires']<=history.memory.clock()):
                raise Conflict('记忆已更新，请重新查找。')
        label = '有效记忆 · '+row['role']
    else:
        label = history.knowledge.label(row)
    return dict(corpus=source, label=label, ref=row['ref'], revision=row['revision'],
                role=source, text=row['body'], match=match, code=digest(row['ref'])[:12])


def detail(history, db, source, fields, dialog):
    where, args = visible(source, dialog)
    row = db.execute(FIELDS+BASE+where+' and d.ref=? and d.revision=?',
                     args+[fields['ref'],fields.get('revision')]).fetchone()
    if not row:
        raise Conflict('原资料已更新或不可用，请重新查找。')
    rows = [row]
    if source=='knowledge' and not fields.get('single'):
        rows = db.execute(FIELDS+BASE+'d.source=? and d.position between ? and ? order by d.position',
                          (row['source'],row['position']-1,row['position']+1)).fetchall()
    return [item(history,source,r,'原文') for r in rows]


def open_sources(stack, history, wanted, dialog=None):
    dbs, states, versions = {}, {}, {}
    for index, sources in ((history.knowledge,('knowledge',)),(history.index,('memory','history'))):
        selected = [key for key in sources if key in wanted]
        if not selected:
            continue
        try:
            if index is history.knowledge and not index.enabled():
                states['knowledge'] = dict(state='unavailable')
                continue
            db = stack.enter_context(index.connection())
            if index is history.knowledge:
                state = index.sync(db)
                state['state'] = 'partial' if state['failed'] else 'ok'
                states['knowledge'] = state
            else:
                archives,errors = index.sync(db)
                if 'history' in selected:
                    states['history'] = coverage(archives,errors,dialog)
                if 'memory' in selected:
                    states['memory'] = dict(state='ok')
            version = tuple(db.execute('select instance,generation from meta').fetchone())
            for key in selected:
                dbs[key],versions[key] = db,version
        except ERRORS as exc:
            index.problem = type(exc).__name__
            history.wake.set()
            for key in selected:
                states[key] = dict(state='unavailable')
    return dbs,states,versions


def summary(states, mode):
    notes, broken = [], 0
    for source,c in states.items():
        name = LABELS[source]
        if c['state'] in ('partial','unavailable'):
            broken += 1
            notes.append(name+('范围不完整，请核对目录和原件' if c['state']=='partial' else '暂不可用'))
        if c.get('skipped'):
            notes.append('%s过滤 %d %s' % (name,c['skipped'],'行' if source=='knowledge' else '条'))
        if mode=='hybrid' and c['state'] not in ('unavailable','empty'):
            if 'vectors' not in c:
                notes.append(name+'语义不可用，仅按文字或目录找')
            elif c['vectors'] < c['total']:
                notes.append('%s语义覆盖 %d/%d' % (name,c['vectors'],c['total']))
    unavailable = all(s['state']=='unavailable' for s in states.values())
    state = 'unavailable' if unavailable else 'partial' if broken else 'ok'
    return dict(state=state,sources=states), notes


def query(history, fields, corpus, dialog=None):
    wanted = tuple(LABELS) if corpus=='all' else (corpus,)
    mode = 'detail' if 'ref' in fields else fields.get('mode','exact')
    vector = None
    if 'ref' not in fields:
        q = fields.get('query')
        if (not isinstance(q,str) or not q.strip() or len(q)>1024 or len(q.split())>32
                or fields.get('author','all')!='all'
                or fields.get('query_date') or mode not in ('exact','hybrid')):
            raise Conflict('请输入检索词，日期、作者和话题筛选仅适用于查历史。')
        words = fold(q).split()
        if mode=='hybrid' and history.vectors:
            try:
                vector = history.vectors.question(' '.join(words))
            except FAILURES:
                vector = None  # explicit per-source notice below
    with ExitStack() as stack:
        dbs,states,versions = open_sources(stack, history, wanted, dialog)
        cursor = None
        try:
            if mode=='detail':
                if corpus not in dbs or not isinstance(fields.get('revision'),str):
                    raise Conflict('原资料不可用，请重新查找。')
                rows = detail(history,dbs[corpus],corpus,fields,dialog)
            else:
                groups = []
                for source in wanted:
                    if source in dbs:
                        ranked = candidates(history,dbs[source],source,words,mode,vector,states[source],dialog)
                        groups.append([(source,k,label) for k,label in ranked])
                # Incomparable scores and corpus sizes: preserve order within each source.
                ordered = [v for group in zip_longest(*groups) for v in group if v]
                signature = digest([dialog,versions,words,corpus,mode,ordered,states])
                current = fields.get('cursor')
                if current and (not isinstance(current,dict) or current.get('signature')!=signature
                                or type(current.get('pos'))!=int or current['pos']<0):
                    raise Conflict('来源或排序已更新，请重新查找。')
                pos = current['pos'] if current else 0
                size = 5 if fields.get('tool') else 20
                rows = []
                for source,key,label in ordered[pos:pos+size]:
                    row = dbs[source].execute(FIELDS+BASE+'d.id=?',(key,)).fetchone()
                    rows.append(item(history,source,row,label))
                if len(ordered)>pos+size:
                    cursor = dict(signature=signature,pos=pos+size)
        except Conflict:
            raise
        except ERRORS:
            history.wake.set()
            raise Conflict('检索资料正在变化或暂不可用，请重新查找。') from None
    status,notes = summary(states,mode)
    if not rows and status['state']!='unavailable':
        notes.append('所选范围未找到匹配')
    return dict(items=rows, next=cursor, coverage=status, note=' · '.join(notes), mode=mode)
