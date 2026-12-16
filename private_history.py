import os
"""Shared private search for Telegram, HTTP, and native Pi. No execution or approval path."""
import datetime
import re
import json
import sqlite3
import threading
import time

from private_index import CST, EPOCH, ERRORS, Index, encode, fold, micros, stamp
from private_memory import Conflict, digest
from private_knowledge import Knowledge
from private_vectors import FAILURES, SIGNATURE, scores

HELP = '用法：/history 读书 原文，或 /history 2026-12-07 [关键词]。时间按北京。'


def parse(req, dialog):
    q = req.get('query', '')
    day = req.get('query_date', '')
    author, scope = req.get('author', 'all'), req.get('scope', 'all')
    mode = req.get('mode', 'exact')
    if (not isinstance(q, str) or len(q) > 1024 or not isinstance(day, str)
            or author not in ('user', 'assistant', 'all') or scope not in ('all', 'here')
            or scope == 'here' and not dialog or mode not in ('exact', 'hybrid')):
        raise Conflict(HELP)
    words = fold(q).split()
    if not day and words and re.fullmatch(r'\d{4}-\d+(?:-\d+)?', words[0]):
        day = words.pop(0)
    if not day and not words or len(words) > 32:
        raise Conflict(HELP)
    where, args = ["d.source!='@memory'"], []
    if day:
        try:
            if not re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?', day):
                raise ValueError
            dt = datetime.date.fromisoformat(day + ('-01' if len(day) == 7 else ''))
            end = ((dt.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
                   if len(day) == 7 else dt + datetime.timedelta(days=1))
        except (ValueError, OverflowError):
            raise Conflict('日期无效，请用 YYYY-MM 或 YYYY-MM-DD。') from None
        where.append('d.at>=? and d.at<?')
        args.extend(micros(v.isoformat()+'T00:00:00+08:00') for v in (dt, end))
    if author != 'all':
        where.append('d.role=?')
        args.append(author)
    if scope == 'here':
        where.append('s.dialog=?')
        args.append(dialog)
    return words, ' and '.join(where), args, mode if words else 'exact'


def exact(words):
    if not words:
        return '', []
    phrases = ' AND '.join('"'+encode(w)+'"' for w in words)
    return (' and d.id in (select rowid from doc_fts where doc_fts match ?)' +
            ' and instr(d.folded,?)>0'*len(words)), [phrases, *words]


BASE = ' from documents d join sources s on d.source=s.source where s.error="" and '
FIELDS = 'select d.*,s.dialog,s.stamp'


def coverage(sources, errors, only=None):
    valid = [s for s in sources if not only or s['dialog'] == only]
    invalid = {s['dialog'] for s in valid if s['error']} | {k for k in errors if not only or only == k}
    good = sum(not s['error'] for s in valid)
    state = ('partial' if good else 'unavailable') if invalid else ('ok' if good else 'empty')
    return dict(state=state, available=good, failed=len(invalid), skipped=sum(s['skipped'] for s in valid))


def note(data):
    c = data['coverage']
    msg = {'partial': '范围不完整 · %d 个对话不可用' % c['failed'], 'unavailable': '归档暂时不可用',
           'empty': '暂无可查归档', 'ok': ''}[c['state']]
    if not data['items'] and c['state'] in ('ok', 'partial'):
        msg += ' 已归档的私人对话中未找到'
    return ' · '.join(filter(None, [msg.strip(), c.get('notice'), '已过滤 %d 条' % c['skipped'] if c['skipped'] else '']))


class History:
    def __init__(self, memory):
        self.memory = memory
        self.index = Index(memory)
        self.knowledge = Knowledge(memory, Path(os.environ['AGENT_CHAT_EXPERIENCE_DIR']) if os.environ.get('AGENT_CHAT_EXPERIENCE_DIR') else memory.root.parent/'experience')
        self.wake = threading.Event()
        self.vectors = None

    def close(self):
        if self.vectors:
            self.vectors.close()

    def maintain(self, stop):
        try:
            while not stop.is_set():
                try:
                    with self.index.connection() as db:
                        self.index.sync(db)
                    if self.vectors and self.vectors.step(self.index):
                        continue
                except ERRORS as exc:
                    self.index.problem = type(exc).__name__
                    if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
                        self.index.quarantine()
                # A separate partition keeps external evidence out of chat review and injection.
                kb = self.knowledge
                if kb.enabled():
                    try:
                        with kb.connection() as db:
                            kb.sync(db)
                        if self.vectors and self.vectors.step(kb):
                            continue
                    except ERRORS as exc:
                        kb.problem = type(exc).__name__
                        if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
                            kb.quarantine()
                self.wake.wait(2)
                self.wake.clear()
        finally:
            self.close()

    def rank(self, db, where, args, question):
        count, ready = db.execute('select count(*),count(e.doc)' + BASE.replace(' where s.error',
            ' left join embeddings e on e.doc=d.id and e.part=0 and e.signature=? where s.error') + where,
            [SIGNATURE, *args]).fetchone()
        if not ready:
            return [], count, ready
        cursor = db.execute('select d.id,e.vector' + BASE.replace(' where s.error',
            ' join embeddings e on e.doc=d.id and e.signature=? where s.error') + where, [SIGNATURE, *args])
        return scores(cursor, question), count, ready

    def topics(self, prompt, dialog=None):
        if not prompt or not self.vectors:
            return []
        with self.index.connection() as db:
            where = "d.source='@memory' and d.role like 'topic:%'"
            args = []
            if dialog:
                where += " and d.ref in (select ref from memory_scope where owner in ('',?))"
                args.append(dialog)
            if not db.execute('select 1'+BASE+where+' limit 1',args).fetchone():
                return []
        try:
            question = self.vectors.question(prompt)
            with self.index.connection() as db:
                ranked, _, _ = self.rank(db, where, args, question)
                # Require both an absolute match and separation from unrelated alternatives.
                if not ranked or ranked[0][0] < .63 or len(ranked)>1 and ranked[0][0]-ranked[1][0]<.045:
                    return []
                return [dict(db.execute('select ref,revision from documents where id=?',
                                        (ranked[0][1],)).fetchone())]
        except FAILURES:
            return []

    def mixed(self, db, words, where, args, question, coverage):
        try:
            ranked, total, ready = self.rank(db, where, args, question)
        except FAILURES as exc:
            self.vectors.problem = type(exc).__name__
            ranked, total, ready = [], 0, 0
        coverage.update(vectors=ready, total=total)
        if not ready:
            return None
        if ready < total:
            coverage['notice'] = '语义覆盖 %d/%d，未完成部分只能按原词找' % (ready,total)
        clause, params = exact(words)
        exact_ids = [r[0] for r in db.execute('select d.id'+BASE+where+clause+
                                     ' order by d.at desc,d.ref limit 30', args+params)]
        merged = {}
        for ids in (exact_ids, [i for score,i in ranked if score>=.50]):
            for rank, ident in enumerate(ids, 1):
                merged[ident] = merged.get(ident, 0) + 1/(60+rank)
        result = []
        for ident in sorted(merged, key=lambda i:(-merged[i], i not in exact_ids)):
            row = dict(db.execute(FIELDS+BASE+'d.id=?', (ident,)).fetchone())
            row['match'] = '精确' if ident in exact_ids else '相近'
            result.append(row)
        return result

    def query(self, req, dialog=None):
        started = time.monotonic()
        ref = req.get('ref')
        corpus = req.get('corpus', 'history')
        if isinstance(ref, str):
            corpus = {'pi':'history','memory':'memory','kb':'knowledge'}.get(ref.partition(':')[0], 'history')
        if corpus not in ('history','knowledge','memory','all'):
            raise Conflict('未知检索范围。')
        scope = req.get('scope','here' if dialog else 'all')
        if scope not in ('here','all') or scope=='here' and not dialog:
            raise Conflict('无法核实话题范围。')
        local = dialog if scope=='here' else None
        if corpus!='history':
            from unified_search import query
            result = query(self, req, corpus, local)
            print('AgentsBot search: corpus=%s available=%d matches=%d ms=%d' %
                  (corpus, result['coverage']['state']!='unavailable', len(result['items']),
                   (time.monotonic()-started)*1000), flush=True)
            return result
        req = dict(req,scope=scope)
        vector = None
        if req.get('mode') == 'hybrid' and self.vectors and 'ref' not in req:
            words, _, _, _ = parse(req, dialog)
            if words:
                try:
                    vector = self.vectors.question(' '.join(words))
                except FAILURES:
                    vector = None  # exact fallback is explicitly labeled in the result
        try:
            with self.index.connection() as db:
                result = self._query(db, req, dialog, vector)
        except Conflict:
            raise
        except ERRORS as exc:
            self.index.problem = type(exc).__name__
            self.wake.set()
            raise Conflict('历史索引暂时不可用，请稍后再查。') from None
        print('AgentsBot history: success=1 matches=%d ms=%d' %
              (len(result['items']), (time.monotonic()-started)*1000), flush=True)
        return result

    def _query(self, db, req, dialog, vector):
        sources, errors = self.index.sync(db)
        c = coverage(sources, errors, dialog if req.get('scope') == 'here' else None)
        next_cursor = None
        size = 5 if req.get('tool') else 20
        if 'ref' in req:
            ref = req['ref']
            row = db.execute(FIELDS + BASE + "d.ref=? and d.revision=? and d.source!='@memory'",
                             (ref, req.get('revision'))).fetchone() if isinstance(ref, str) else None
            if not row or req['scope']=='here' and row['dialog']!=dialog:
                raise Conflict('这条归档已变化或不可用，请重新查找。')
            rows = [row]
            if not req.get('single'):
                for relation, order in (('<', 'desc'), ('>', 'asc')):
                    other = db.execute(FIELDS + BASE + f'd.source=? and d.position{relation}? order by d.position {order} limit 1',
                                       (row['source'], row['position'])).fetchone()
                    if other:
                        rows.insert(0 if relation == '<' else len(rows), other)
            mode = 'detail'
        else:
            words, where, args, mode = parse(req, dialog)
            instance, generation = db.execute('select instance,generation from meta').fetchone()
            signature = digest([instance, generation, where, args, words, mode])
            cursor = req.get('cursor')
            if cursor and (not isinstance(cursor, dict) or cursor.get('signature') != signature):
                raise Conflict('检索范围已更新，请重新查找。')
            if mode == 'hybrid':
                mixed = self.mixed(db, words, where, args, vector, c) if vector is not None else None
                if mixed is None:
                    c['notice'] = '语义暂不可用，本次只按原词查找'
                    mode = 'exact'
                else:
                    page_version = digest([r['ref'] for r in mixed])
                    pos = cursor.get('pos') if cursor else 0
                    if type(pos) is not int or pos<0 or cursor and cursor.get('page') != page_version:
                        raise Conflict('语义索引已更新，请重新查找。')
                    rows = mixed[pos:pos+size]
                    if len(mixed)>pos+size:
                        next_cursor = dict(signature=signature, pos=pos+size, page=page_version)
            if mode=='exact' and cursor and 'page' in cursor:
                raise Conflict('语义模式已变化，请重新搜索。')
            if mode == 'exact':
                clause, params = exact(words)
                if cursor:
                    if type(cursor.get('at')) is not int or not isinstance(cursor.get('ref'), str):
                        raise Conflict('翻页位置已过期。')
                    clause += ' and (d.at<? or (d.at=? and d.ref>?))'
                    params.extend([cursor['at'], cursor['at'], cursor['ref']])
                rows = db.execute(FIELDS + BASE + where + clause + ' order by d.at desc,d.ref limit ?',
                                  args+params+[size+1]).fetchall()
                if len(rows) > size:
                    rows = rows[:size]
                    next_cursor = dict(signature=signature, at=rows[-1]['at'], ref=rows[-1]['ref'])
        items = self.archive_items(rows,mode)
        result = dict(items=items, coverage=c, mode=mode, next=next_cursor)
        result['note'] = note(result)
        return result

    def archive_items(self, rows, mode):
        checked = set()
        items = []
        for row in rows:
            if row['source'] not in checked:
                if stamp(self.memory.root/'history'/row['source']) != row['stamp']:
                    self.wake.set()
                    raise Conflict('归档正在更新，请重新查找。')
                checked.add(row['source'])
            dt = (EPOCH + datetime.timedelta(microseconds=row['at'])).astimezone(CST)
            items.append(dict(ref=row['ref'], revision=row['revision'], role=row['role'], text=row['body'],
                              at=row['at'], date=dt.strftime('%Y-%m-%d %H:%M:%S'), code=digest(row['ref'])[:12],
                              match=row['match'] if mode == 'hybrid' else '原文' if mode == 'detail' else '精确'))
        if items:
            # Only explicit provenance links can establish that a source supported a retired preference.
            with self.memory.locked() as state:
                live = {v['version'] for v in state['active'].values()
                        if not v['expires'] or v['expires'] > self.memory.clock()}
                superseded, current = set(), set()
                if state['format']==2:
                    for version, meta in state.sql.execute("select version,metadata from versions "
                                                         "where json_type(metadata,'$.evidence')='array'"):
                        group = current if version in live else superseded
                        group.update((e['ref'],e['revision']) for e in json.loads(meta)['evidence'])
                for item in items:
                    ident = item['ref'],item['revision']
                    if ident in superseded and ident not in current:
                        item['match'] += ' · 关联记忆已失效，仅作历史'
                        item['historical_only'] = True
        return items
