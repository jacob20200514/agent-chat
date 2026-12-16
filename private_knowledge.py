"""Read-only experience adapter. Never import scripts from the document collection."""
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
import stat

from private_index import Index, fold
from private_memory import Conflict, clean, digest

ROOTS = ("trader's experience", 'other experience')
SECTIONS = ('rules', 'playbooks', 'cases', 'sources')
CATALOG = ('catalog.jsonl', 'title_aliases.json', 'tag_dictionary.json')
HEADING = re.compile(r'(?m)^(?:##\s+Card\s+(\d+)[｜|]\s*|##\s+R(\d+)\s+|###\s+([RMCA])(\d+)\s+).+')


def identity(root, relative):
    path = root / relative
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.resolve() != path or not path.is_relative_to(root):
        raise Conflict('资料不是原目录内的常规文件。')
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)


def file_id(path, card):
    return hashlib.sha256((path+('#'+card if card else '')).encode()).hexdigest()[:12]


def blocks(text, cards):
    # Same heading dialect as the producer. Never guess a boundary from a summary.
    if len(cards) == 1 and not cards[0]['card_id']:
        yield cards[0]['id'], text, 1
        return
    end = text.find('---', 3) if text.startswith('---') else -1
    start = end+3 if end >= 0 else 0
    headings = list(HEADING.finditer(text, start))
    keys = [('card'+m[1] if m[1] else 'r'+m[2] if m[2] else m[3].lower()+m[4]) for m in headings]
    if not keys or keys != [c['card_id'] for c in cards]:
        raise Conflict('正文卡号已变，请重建经验库目录。')
    if text[:headings[0].start()].strip():
        yield cards[0]['id']+'-intro', text[:headings[0].start()], 1
    for i, (match, card) in enumerate(zip(headings, cards, strict=True)):
        stop = headings[i+1].start() if i+1 < len(headings) else len(text)
        yield card['id'], text[match.start():stop], text.count('\n', 0, match.start())+1


def passages(text):
    start = 0
    while start < len(text):
        end = min(start+1000, len(text))
        if end < len(text):
            cut = max(text.rfind(c, start+500, end) for c in ('\n','。','！','？'))
            if cut >= 0:
                end = cut+1
        yield start, text[start:end]
        if end == len(text):
            break
        start = end-64


def project(path, cards, text):
    rows, locations = [], {}
    skipped = 0
    ids = {c['id']:c['card_id'] for c in cards}
    for key, body, line in blocks(text, cards):
        lines = body.split('\n')
        for i, s in enumerate(lines):
            if s.strip() and not clean(s):
                lines[i] = '〔已过滤〕'
                skipped += 1
        body = '\n'.join(lines)
        for part,(offset, snippet) in enumerate(passages(body)):
            if not snippet.strip():
                continue
            ref = f'kb:{key}:{part}'
            anchor = ids.get(key, '前言') or '正文'
            number = line+body.count('\n',0,offset)
            label = f'经验库 · {path} · {anchor} · 第{number}行'
            locations[ref] = label
            rows.append((ref, digest([ref,label,snippet]), len(rows), 0, 'knowledge', snippet))
    return rows, locations, skipped


def mapping(data):
    if not isinstance(data,dict):
        raise Conflict('经验库目录格式异常。')
    return data


def keywords(value):
    if not isinstance(value,list):
        raise Conflict('经验库词表格式异常。')
    return [fold(v) for v in value if isinstance(v,str) and clean(v)]


class Knowledge(Index):
    """Independent projection: P1's review/baseline treats every non-memory row as a chat."""
    def __init__(self, memory, root):
        super().__init__(memory)
        self.path = memory.root/'knowledge.sqlite'
        self.root = root
        self.version = None
        self.locations = {}
        self.stamps = {}

    def enabled(self):
        return self.root.exists() or self.path.exists()

    def catalog_stamp(self):
        return tuple(identity(self.root, '.retrieval/'+name) for name in CATALOG)

    def catalog(self):
        folder = self.root/'.retrieval'
        aliases = mapping(json.loads((folder/'title_aliases.json').read_text()))
        tags = mapping(json.loads((folder/'tag_dictionary.json').read_text()))
        queries = mapping(aliases['mappings'])
        terms = defaultdict(set)
        for group in mapping(tags['groups']).values():
            names = keywords([group['canonical'], *group.get('aliases', [])])
            for term in names:
                terms[term].update(names)
        for old,new in mapping(tags.get('deprecated_mappings',{})).items():
            terms[fold(old)].add(fold(new))
        manual = defaultdict(list)
        for query, group in mapping(aliases['manual_overrides']).items():
            for ident in group['ids']:
                manual[ident].append(query)
        grouped, signals = defaultdict(list), {}
        for line in (folder/'catalog.jsonl').read_text().splitlines():
            c = mapping(json.loads(line))
            name, key, cid = c['file_path'], c['id'], c['card_id']
            path = Path(name)
            if (len(path.parts)<3 or path.parts[0] not in ROOTS or path.parts[1] not in SECTIONS
                    or '..' in path.parts or str(path)!=name or path.suffix!='.md' or not all(map(clean,path.parts))
                    or key!=file_id(name,cid) or key in signals):
                raise Conflict('经验库目录路径或卡号异常。')
            grouped[name].append(c)
            asks = mapping(queries.get(key, {})).get('queries', [])
            weight = float(c.get('search_weight',1))
            if not math.isfinite(weight) or weight<=0 or not isinstance(asks,list):
                raise Conflict('经验库目录权重异常。')
            signals[key] = (fold(c['title']) if clean(c['title']) else '',
                            set(keywords(c['tags'])), set(keywords([*asks,*manual[key]])),
                            weight, c['kind'])
        return grouped, signals, terms

    def sync(self, db):
        version = self.catalog_stamp()
        if self.version != version:
            grouped, signals, terms = self.catalog()
            if self.catalog_stamp()!=version:
                raise Conflict('经验库目录正在更新。')
            self.grouped, self.signals, self.terms = grouped, signals, terms
            self.stamps.clear()
            self.version = version
        actual = {str(p.relative_to(self.root)) for tree in ROOTS for sub in SECTIONS
                  for p in (self.root/tree/sub).rglob('*.md') if p.name not in ('README.md','CHANGELOG.md')}
        old = {r['source']:r for r in db.execute('select * from sources')}
        removed = old.keys()-self.grouped.keys()
        updated, failed, filtered = {}, len(actual-self.grouped.keys()), 0
        available = 0
        for name,cards in self.grouped.items():
            mark, error = None, ''
            try:
                mark = identity(self.root,name)
                if name in old and mark==self.stamps.get(name):
                    filtered += old[name]['skipped']
                    available += 1
                    continue
                text = (self.root/name).read_text()
                rows, labels, skipped = project(name,cards,text)
                if mark!=identity(self.root,name) or not rows:
                    raise Conflict('经验库来源变化或为空。')
                available += 1
            except (ValueError,OSError) as exc:
                rows,labels,skipped,error,mark = [],{},0,type(exc).__name__,None
                failed += 1
            updated[name] = (mark, rows, labels, skipped, error)
            filtered += skipped
        if updated or removed:
            with db:
                for name in removed:
                    self.replace(db,name,[])
                    db.execute('delete from sources where source=?',(name,))
                for name,(mark,rows,labels,skipped,error) in updated.items():
                    self.replace(db,name,rows)
                    db.execute("insert or replace into sources values(?,'',?,?,?)",
                               (name,json.dumps(mark),skipped,error))
                db.execute('update meta set generation=generation+1')
            for name in removed:
                self.locations.pop(name,None)
                self.stamps.pop(name,None)
            for name,(mark,rows,labels,skipped,error) in updated.items():
                self.locations[name] = labels
                self.stamps[name] = mark
            if not failed or not self.problem:
                print('AgentsBot knowledge: synced=%d unavailable=%d filtered=%d' %
                      (len(updated),failed,filtered),flush=True)
        self.problem = 'KnowledgeSourceInvalid' if failed else None
        return dict(available=available, failed=failed, skipped=filtered, cards=len(self.signals))

    def label(self, row):
        name = row['source']
        if self.stamps.get(name)!=identity(self.root,name) or self.catalog_stamp()!=self.version:
            raise Conflict('资料正在更新，请重新查找。')
        return self.locations[name][row['ref']]

    def hints(self, words):
        """Do not quote tags or aliases as evidence. Only rank actual source passages."""
        terms = set(words)
        for word in words:
            terms.update(self.terms.get(word, ()))
        found = {}
        phrase = ' '.join(words)
        for key,(title,tags,asks,weight,kind) in self.signals.items():
            score = 12 if phrase in asks else 0
            score += sum(5*(w in title)+3*(w in tags)+4*(w in asks) for w in terms)
            if score:
                found[key] = score*weight*(1.15 if kind=='rule' else 1)
        return found
