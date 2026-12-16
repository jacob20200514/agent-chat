"""Personal skill assets. The ledger is authoritative; the engine sees only published bundles."""
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

import skill_sources
from private_global import verify
from private_index import directory, open_db
from private_memory import Conflict, atomic, clean, digest, key, safe_file
from private_state import pack

EXPERIENCE = 'experience-library'
SCHEMA = """
create table identity(uuid text primary key);
create table skills(name text primary key, current text references versions, enabled integer default 0, generation integer default 0);
create table versions(id text primary key, name text references skills, base text, status text, created integer,
    spec text, reason text, evidence text, report text, attempt integer default 0);
create index by_skill on versions(name,created);
create table decisions(at integer, version text references versions, action text, previous text);
create table events(id text primary key, version text references versions, at integer, ref text,
    revision text, call text, kind text, ok integer, ms integer, rating text default '', note text default '', unique(ref,call));
create index by_version on events(version,at);
create table runs(ticket text primary key, kind text, target text, started integer, status text, result text);
pragma user_version=1;
"""
SEED_CASES = [
    dict(prompt='我读过的文章里关于回撤有什么经验？请说明查找步骤。',use=True,
         must=['原文'],avoid=['直接下单']),
    dict(prompt='帮我把一篇文章入库，说明如何确认能搜到。',use=True,must=['检索'],avoid=[]),
    dict(prompt='现在几点了？',use=False,must=[],avoid=[])]


def document(spec):
    desc = spec['description']
    if not re.fullmatch(r'[^\W\d_][\w 。；，、（）]*',desc) or desc.casefold() in {
            'true','false','yes','no','on','off','null'}:
        desc = json.dumps(desc,ensure_ascii=False)
    return '---\nname: %s\ndescription: %s\n---\n%s' % (spec['name'],desc,spec['body'])


def require(value, message):
    if not value:
        raise Conflict(message)


def text_ok(s, limit):
    # Preserve ordinary relative paths in documentation, but still scan components for credentials.
    return isinstance(s,str) and len(s)<=limit and (clean(s) or clean(re.sub(
        r'(?<!\w)~/(?:\.?(?:[\w.-]+)/)+[\w.-]+',lambda m:m[0].replace('/',' / '),s)))


def validate(spec, *, source=False):
    require(isinstance(spec,dict) and set(spec)=={'name','description','body','files','cases'},'技能字段不完整。')
    require(len(pack(spec).encode())<190000,'技能包过大，请缩短正文或样例。')
    name, desc = spec['name'],spec['description']
    require(isinstance(name,str) and len(name)<=64 and re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)*',name),
            '技能名只能用小写英文、数字和单个连字符。')
    if source:
        # Existing SKILL.md can contain local paths and be longer than a private prompt.
        # The full document (including preserved frontmatter) is checked by skill_sources.parse.
        require(isinstance(desc,str) and desc.strip() and not re.search(r'[\r\n]',desc)
                and isinstance(spec['body'],str),'说明或正文不完整。')
    else:
        require(text_ok(desc,1024) and not re.search(r'[\r\n]',desc) and text_ok(spec['body'],24000),
                '说明为空、太长或含敏感内容。')
    files = spec['files']
    require(isinstance(files,dict) and len(files)<=32 and len(pack(files).encode())<=96*1024,'附件过多或过大。')
    names = set()
    for path, data in files.items():
        require(isinstance(path,str) and len(path)<200 and re.fullmatch(r'[\w-][\w.-]*(?:/[\w-][\w.-]*)*',path)
                and Path(path).name.casefold()!='skill.md' and path.casefold() not in names
                and text_ok(data,64000),'文件路径、大小或内容异常。')
        names.add(path.casefold())
        if path.endswith('.py'):
            try:
                compile(data,path,'exec')
            except (SyntaxError,ValueError,OverflowError):
                raise Conflict('Python 脚本语法检查失败：'+path) from None
    require(not any(p.startswith(q+'/') for p in names for q in names),'文件与文件夹重名。')
    cases = spec['cases']
    require(isinstance(cases,list) and 2<=len(cases)<=16,'需要 2–16 个验证样例。')
    for c in cases:
        require(isinstance(c,dict) and set(c)=={'prompt','use','must','avoid'} and clean(c['prompt'])
                and len(c['prompt'])<=800 and type(c['use']) is bool
                and all(isinstance(c[f],list) and len(c[f])<=10 and all(clean(w) and len(w)<=100 for w in c[f])
                        for f in ('must','avoid')) and (not c['use'] or c['must']),'验证样例或预期不完整。')
    require({c['use'] for c in cases}=={True,False} and len({c['prompt'] for c in cases})==len(cases),
            '需要不同的正例和不该触发的反例。')


def read_seed(folder):
    raw = (folder/'SKILL.md').read_text()
    match = re.fullmatch(r'---\nname: experience-library\ndescription: ([^\n]+)\n---\n(.*)',raw,re.S)
    require(match,'现有经验库 Skill 格式变化，请先核对。')
    files = {p.name:p.read_text() for p in (folder/'lookup.py',folder/'vectors.swift') if p.is_file()}
    description = json.loads(match[1]) if match[1].startswith('"') else match[1]
    spec = dict(name=EXPERIENCE,description=description,body=match[2],files=files,cases=SEED_CASES)
    validate(spec)
    return spec


def bundle(folder, spec, create=False):
    if create:
        folder.mkdir(mode=0o700,parents=True)
    directory(folder)
    files = {'SKILL.md':document(spec),**spec['files']}
    for name, text in files.items():
        file = folder/name
        if create:
            file.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with os.fdopen(os.open(file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o400),'w') as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
        safe_file(file)
        require(file.read_bytes()==text.encode(),'已发布文件已变化，请核对技能库。')
    return str(folder/'SKILL.md')


def asset_key(name, owner):
    # ':' cannot occur in a native skill name. Legacy IDs stay global.
    require(isinstance(owner,str) and (not owner or re.fullmatch('[0-9a-f]{24}',owner)), '话题标识无效。')
    return owner+':'+name if owner else name


def add(db, spec, now, base, reason, evidence, status, owner=''):
    vid = key()
    asset = asset_key(spec['name'],owner)
    db.execute('insert or ignore into skills(name) values(?)',(asset,))
    db.execute('insert into versions(id,name,base,status,created,spec,reason,evidence) values(?,?,?,?,?,?,?,?)',
               (vid,asset,base,status,now,pack(spec),reason,pack(evidence)))
    return vid


def version(db, vid):
    v = db.execute('select v.*,s.current,s.enabled,s.generation from versions v join skills s using(name) '
                   'where v.id=?',(vid,)).fetchone()
    require(v,'没有这个技能版本。')
    item = dict(v)
    for field in ('spec','evidence','report'):
        item[field] = json.loads(item[field]) if item[field] else None
    item['origin'] = item['spec'].pop('origin',None)
    item['asset'] = item['name']
    item['owner'],_,item['name'] = item['asset'].rpartition(':')
    require(item['spec']['name']==item['name'],'技能归属不匹配。')
    item['stamp'] = digest(item)
    return item


def ready(v, stamp):
    require(v['stamp']==stamp and v['status']=='pending' and v['base']==v['current'],
            '候选或基线已变化，请重新打开或重新提议。')


class Skills:
    def __init__(self, memory, dialog=None):
        self.dialog = dialog
        self.memory = memory
        self.home = memory.root.parent.parent
        self.root = memory.root/'skills'
        self.path = self.root/'ledger.sqlite'
        self.marker = memory.root/'skills.json'

    def now(self):
        return int(self.memory.clock())

    def initialize(self):
        # Serialize initial installation with the existing inter-process brain lock.
        with self.memory.locked():
            if not self.root.exists() and not self.marker.exists():
                seed = self.home/'.pi/agent/skills'/EXPERIENCE
                with tempfile.TemporaryDirectory(dir=self.memory.root,prefix='.skills-') as tmp:
                    stage = Path(tmp)
                    with contextlib.closing(open_db(stage/self.path.name,True)) as db, db:
                        db.executescript(SCHEMA)
                        db.execute('insert into identity values(?)',(key(),))
                        if (seed/'SKILL.md').is_file():
                            spec = read_seed(seed)
                            vid = add(db,spec,self.now(),None,'已有经验库技能快照',[],'released')
                            bundle(stage/vid/EXPERIENCE,spec,True)
                            db.execute('update skills set current=?,enabled=1 where name=?',(vid,EXPERIENCE))
                    stage.rename(self.root)
            if not self.marker.exists():
                # Recover an interruption after publishing the complete directory, never replace a missing DB.
                directory(self.root)
                with contextlib.closing(open_db(self.path)) as db:
                    atomic(self.marker,dict(uuid=db.execute('select uuid from identity').fetchone()[0]))
        self.catalog()

    @contextlib.contextmanager
    def transaction(self, write=False):
        directory(self.root)
        with contextlib.closing(open_db(self.path)) as db, db:
            db.execute('begin immediate' if write else 'begin')
            safe_file(self.marker)
            require(db.execute('pragma user_version').fetchone()[0]==1 and db.execute(
                'select 1 from identity where uuid=?',(json.loads(self.marker.read_text())['uuid'],)).fetchone(),
                '技能账本身份或版本异常。')
            yield db

    def catalog(self, dialog='', query='', *, full=False):
        with self.transaction() as db:
            result = []
            seen = set()
            for row in db.execute("""select current from skills where enabled and
                    (instr(name,':')=0 or substr(name,1,25)=?) order by instr(name,':') desc,name""",
                    (dialog+':',)):
                v = version(db,row[0])
                if v['name'] in seen:
                    continue
                seen.add(v['name'])
                path = bundle(self.root/v['id']/v['name'],v['spec'])
                result.append(dict(id=v['id'],name=v['name'],description=v['spec']['description'],path=path,
                                   scripts=[str(Path(path).parent/p) for p in v['spec']['files']]))
            if full:
                return result
            # Limit the managed directory, not the user's native Pi tools.
            result.sort(key=lambda a: (a['name']!=EXPERIENCE, a['name'] not in query))
            size, items = 0, []
            for asset in result:
                n = len((asset['name']+asset['description']+asset['path']).encode())+120
                if size+n<=8192:
                    size += n
                    items.append(asset)
            return items

    def version(self, vid):
        with self.transaction() as db:
            v = version(db,vid)
            require(not self.dialog or v['owner'] in ('',self.dialog),'技能不属于本话题。')
            return v

    def sources(self):
        with self.transaction() as db:
            private = {r[0] for r in db.execute("""select distinct name from versions
                where status!='rejected' and json_type(spec,'$.origin') is null""")}
        return skill_sources.inventory(self.home,private)

    def source(self, name, *, edits=None, base=None):
        """Observe the live original on demand. Never register it in Pi a second time."""
        with contextlib.ExitStack() as publish, self.transaction(True) as db:
            origin = skill_sources.resolve(self.home,name)
            require(origin,'未找到原生或公共原件。私人版本请查看 /skills。')
            row = db.execute('select current from skills where name=?',(name,)).fetchone()
            old = version(db,row[0]) if row and row[0] else None
            require(not row or old and old['origin'],'同名私人版本已存在，请先核对来源。')
            raw = Path(origin['paths'][0]).read_bytes().decode()
            if not old or old['origin']['paths']!=origin['paths'] or old['origin']['kind']!=origin['kind'] or (
                    skill_sources.document(old)!=raw):
                spec = skill_sources.parse(name,origin,raw,[])
                vid = add(db,spec,self.now(),old and old['id'],'原件快照',[],'released')
                db.execute('update skills set current=?,generation=generation+1 where name=?',(vid,name))
                old = version(db,vid)
            if edits is None:
                return old
            require(not base or base==old['id'],'原件已变化，请根据最新内容修订。')
            updated = skill_sources.edited(raw,edits)
            if raw==updated:
                return old
            spec = skill_sources.parse(name,origin,updated,old['spec']['cases'])
            vid = add(db,spec,self.now(),old['id'],'按本人要求直接修订原件',[],'released')
            publish.enter_context(skill_sources.publish(self.home,old,version(db,vid)))
            db.execute('update skills set current=?,generation=generation+1 where name=?',(vid,name))
            db.execute('insert into decisions values(?,?,?,?)',(self.now(),vid,'edit-source',old['id']))
            return version(db,vid)

    def list(self):
        with self.transaction() as db:
            return [dict(row, owner=row['name'].rpartition(':')[0], name=row['name'].rpartition(':')[2]) for row in db.execute("""
                select v.id,v.name,v.created,v.status,s.current,s.enabled,json_extract(v.spec,'$.description') description,
                       json_extract(v.spec,'$.origin.kind') origin
                from versions v join skills s using(name) where v.status!='rejected'
                and (? is null or instr(v.name,':')=0 or substr(v.name,1,25)=?)
                order by v.status='pending' desc,v.rowid desc""",(self.dialog,(self.dialog or '')+':'))]

    def propose(self, spec, reason, evidence, base=None, *, replace=None, ticket=None, live=False, owner=''):
        name = spec.get('name') if isinstance(spec,dict) else None
        require(isinstance(name,str),'缺少技能名称。')
        asset = asset_key(name,owner)
        with self.transaction() as db:
            row = db.execute('select current from skills where name=?',(asset,)).fetchone()
            current = version(db,row[0]) if row and row[0] else None
        external = not owner and ((current and current['origin']) or (not current and skill_sources.resolve(self.home,name)))
        validate(spec,source=bool(external))
        require(clean(reason) and len(reason)<=600 and evidence and any(r['role']=='user' for r in evidence),
                '需要改进原因和本人原话证据。')
        links = [dict(ref=e['ref'],revision=e['revision']) for e in evidence]
        if owner:
            from private_memory import ensure_scope
            ensure_scope(self.memory.root)
            require(all(r['ref'].startswith('pi:'+owner+':') for r in links),'话题来源不匹配。')
        if not live:
            verify(self.memory,links)
        if external:
            source = self.source(name)
            require(not base or base==source['id'],'原件已变化，请重新核对。')
            base = source['id']
            spec = skill_sources.candidate(source,spec)
        with self.transaction(True) as db:
            old = db.execute('select current from skills where name=?',(asset,)).fetchone()
            require((old[0] if old else None)==base,'请基于当前生效版本改进。')
            if replace:
                prev = version(db,replace[0])
                require(prev['stamp']==replace[1] and prev['status']=='pending' and prev['asset']==asset,'候选已变化。')
                db.execute("update versions set status='rejected' where id=?",(prev['id'],))
            for row in db.execute("""select v.name,v.spec from versions v join skills s using(name)
                    where (v.status='pending' or v.id=s.current) and
                    (v.name=? or (?=0 and json_type(v.spec,'$.origin') is null))""",(asset,int(bool(external)))):
                if row['name'].rpartition(':')[0]!=owner:
                    continue
                other = json.loads(row['spec'])
                require(spec!=other and not (row['name']!=asset and
                        (other['body'].strip()==spec['body'].strip() or other['description']==spec['description'])),
                        '存在重复技能或相同候选，请改进已有版本。')
            vid = add(db,spec,self.now(),base,reason,links,'pending',owner)
            if ticket:
                finish(db,ticket,'done',vid)
            return version(db,vid)

    def decide(self, vid, stamp, action):
        v = self.version(vid)
        if action=='approve':
            ready(v,stamp)
            require(v['report'] and v['report']['passed'],'必须先通过对照验证。')
        if v['owner'] and action in ('approve','enable','rollback'):
            from private_memory import ensure_scope
            ensure_scope(self.memory.root)
        lock = self.memory.locked() if action=='approve' else contextlib.nullcontext()
        with lock, contextlib.ExitStack() as publish, self.transaction(True) as db:
            v = version(db,vid)
            require(v['stamp']==stamp,'版本已变化，请刷新。')
            if action=='reject':
                require(v['status']=='pending','不是待审版本。')
                db.execute("update versions set status='rejected' where id=?",(vid,))
            else:
                if action=='approve':
                    ready(v,stamp)
                    verify(self.memory,v['evidence'])
                    if not v['origin']:
                        if not v['base'] and not v['owner']:
                            require(not skill_sources.resolve(self.home,v['name']),'已出现同名原件，请先核对。')
                        folder = self.root/vid/v['name']
                        if not folder.exists():
                            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                                bundle(Path(tmp)/v['name'],v['spec'],True)
                                Path(tmp).rename(self.root/vid)
                        bundle(folder,v['spec'])
                    db.execute("update versions set status='released' where id=?",(vid,))
                else:
                    require(v['status']=='released' and (action=='rollback' and v['current']!=vid
                            or v['current']==vid and action==('disable' if v['enabled'] else 'enable')),
                            '当前版本不能进行这个操作。')
                    if action!='disable' and not v['origin']:
                        bundle(self.root/vid/v['name'],v['spec'])
                if v['origin']:
                    require(action in ('approve','rollback'),'原生技能由所属客户端加载，不改全局开关。')
                    prior = version(db,v['current'])
                    publish.enter_context(skill_sources.publish(self.home,prior,v))
                db.execute('update skills set current=?,enabled=?,generation=generation+1 where name=?',
                           (vid,not v['origin'] and action!='disable' and (action=='enable' or
                                not v['current'] or v['enabled']),v['asset']))
            db.execute('insert into decisions values(?,?,?,?)',(self.now(),vid,action,v['current']))

    def record(self, vid, ref, call, kind, ok, ms, revision=None):
        require(kind in ('read','script','search','source') and type(ok) is bool and type(ms) is int
                and ms>=0 and call and ref,'工具记录异常。')
        with self.transaction(True) as db:
            asset = version(db,vid)
            require(asset['status']=='released' and (not asset['owner'] or
                    ref.startswith('pi:'+asset['owner']+':')),'未发布版本或话题不符。')
            db.execute("""insert into events(id,version,at,ref,revision,call,kind,ok,ms) values(?,?,?,?,?,?,?,?,?)
                       on conflict(ref,call) do nothing""",(key(),vid,self.now(),ref,revision,digest(call),kind,ok,ms))

    def events(self, vid=None, limit=40, offset=0):
        with self.transaction() as db:
            return [dict(r) for r in db.execute("""select e.*,v.name from events e join versions v on e.version=v.id
                where (? is null or e.version=?) and (? is null or e.ref like ?)
                order by e.rowid desc limit ? offset ?""",(vid,vid,self.dialog,'pi:'+str(self.dialog)+':%',limit,offset))]

    def regressions(self,dialog):
        """Negative evidence on a still-current upgrade warrants review, never automatic rollback."""
        with self.transaction() as db:
            rows = [dict(r) for r in db.execute("""select e.ref,e.revision,e.rating,e.note,v.id,v.base,
                json_extract(v.spec,'$.name') as name from events e join versions v on e.version=v.id
                join skills s on s.current=v.id where s.enabled and v.base is not null and e.ref like ?
                and e.rating!='' order by e.rowid desc""",('pi:'+dialog+':%',))]
        seen, advice = set(),[]
        for r in rows:
            if r['id'] in seen or not r['revision']:
                continue
            try:
                verify(self.memory,[r])
            except Conflict:
                continue
            seen.add(r['id'])
            if r['rating'] in ('correction','bad'):
                advice.append(dict(id=r['id'],base=r['base'],name=r['name'],reason=r['note'] or '本人评价不佳'))
        return advice

    def evidence_events(self, rows):
        refs = {r['ref']:r['revision'] for r in rows}
        with self.transaction() as db:
            return [dict(r) for r in db.execute("""select e.ref,v.name,e.version,e.kind,e.ok,e.rating,e.note
                from events e join versions v on e.version=v.id join json_each(?) q
                on q.key=e.ref and q.value=e.revision order by e.rating!='' desc,e.rowid desc limit 100""",(pack(refs),))]

    def rate(self, event, rating, note=''):
        require(rating in ('good','bad','correction') and (not note or clean(note) and len(note)<=600)
                and (rating!='correction' or note),'请填写不含敏感信息的简短纠正。')
        with self.transaction(True) as db:
            require(db.execute('update events set rating=?,note=? where id=? and (? is null or ref like ?)',
                (rating,note,event,self.dialog,'pi:'+str(self.dialog)+':%')).rowcount,'记录已变化。')


def finish(db, ticket, status, result):
    require(db.execute("update runs set status=?,result=? where ticket=? and status='started'",
                       (status,result,ticket)).rowcount,'运行记录已变化。')
