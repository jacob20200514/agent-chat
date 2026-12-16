"""Rebuildable private search projection. Only the verified private bridge owns a writer."""
import contextlib
import datetime
import json
import os
import re
import sqlite3
import stat
import threading
import unicodedata
from pathlib import Path

from private_memory import Conflict, clean, digest, key, safe_file

FORMAT = 'p1.1:' + unicodedata.unidata_version
DIALOG = re.compile('[a-f0-9]{24}')
SESSION = re.compile(r'[0-9a-f-]{36}\.json')
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
CST = datetime.timezone(datetime.timedelta(hours=8))
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error)
SCHEMA = """
CREATE TABLE meta(format TEXT, instance TEXT, generation INTEGER);
CREATE TABLE sources(source TEXT PRIMARY KEY, dialog TEXT, stamp TEXT, skipped INTEGER, error TEXT);
CREATE TABLE documents(
 id INTEGER PRIMARY KEY, source TEXT, ref TEXT UNIQUE, revision TEXT,
 position INTEGER, at INTEGER, role TEXT, body TEXT, folded TEXT,
 UNIQUE(source,position));
CREATE INDEX by_time ON documents(at DESC,ref);
CREATE INDEX by_role ON documents(role,at DESC,ref);
CREATE VIRTUAL TABLE doc_fts USING fts5(encoded,tokenize='ascii',content='',contentless_delete=1,detail=full);
CREATE TABLE embeddings(
 doc INTEGER REFERENCES documents(id) ON DELETE CASCADE, signature TEXT, part INTEGER,
 start INTEGER, end INTEGER, vector BLOB, PRIMARY KEY(doc,signature,part));
"""


def fold(text):
    return unicodedata.normalize('NFKC', text).casefold()


def encode(folded):
    # Already normalized. Re-normalizing a casefold expansion can change the code points.
    return ' '.join('u%x' % ord(c) for c in folded)


def micros(at):
    if not isinstance(at, str):
        raise Conflict('归档时间异常')
    dt = datetime.datetime.fromisoformat(at)
    if not dt.tzinfo:
        raise Conflict('归档时间缺少时区')
    return (dt - EPOCH) // datetime.timedelta(microseconds=1)


def stamp(path):
    return json.dumps(safe_file(path))


def directory(path):
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or path.resolve() != path or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Conflict('归档目录身份异常')


def read_archive(path, original, *, signals=None):
    if stamp(path) != original:
        raise Conflict('归档已变化')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'r') as stream:
        st = os.fstat(stream.fileno())
        if json.dumps([st.st_dev, st.st_ino, st.st_ctime_ns]) != original:
            raise Conflict('归档已变化')
        data = json.load(stream)
    if stamp(path) != original or not isinstance(data, dict) or not isinstance(data['rows'], list):
        raise Conflict('归档不完整')
    skipped = data['skipped']
    if type(skipped) is not int or skipped < 0:
        raise Conflict('归档计数异常')
    rows, seen = [], set()
    for position, r in enumerate(data['rows']):
        if not isinstance(r, dict) or not isinstance(r['id'], str):
            raise Conflict('归档行异常')
        native, _, mid = r['id'].partition(':')
        if (native != path.stem or not re.fullmatch(r'[\w.-]+', mid) or mid in seen
                or r['role'] not in ('user', 'assistant')):
            raise Conflict('消息归属异常')
        seen.add(mid)
        text = r['text']
        if not clean(text) or len(text.encode()) > 4096 or re.search(r'(?m)^(?:>|图片：|文件：|/|!)', text):
            skipped += 1
            continue
        ref = 'pi:' + path.parent.name + ':' + r['id']
        rev = digest([ref, r['at'], r['role'], text])
        rows.append((ref, rev, position, micros(r['at']), r['role'], text))
        if signals is not None and r['role']=='user':
            flag = data.get('signals',{}).get(r['id'])
            if flag in ('hint','repair','incomplete'):
                signals[rev] = flag
    return rows, skipped


def open_db(path, create=False):
    # Never follow SQLite sidecar symlinks or create a missing business database.
    for suffix in ('', '-wal', '-shm', '-journal'):
        candidate = Path(str(path) + suffix)
        try:
            safe_file(candidate)
        except FileNotFoundError:
            if suffix:
                continue
            if not create:
                raise
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute('pragma foreign_keys=on')
    db.execute('pragma temp_store=memory')
    return db


class Index:
    def __init__(self, memory):
        self.memory = memory
        self.path = memory.root / 'search.sqlite'
        self.lock = threading.RLock()
        self.checked = None
        self.problem = None

    @contextlib.contextmanager
    def connection(self):
        with self.lock:
            directory(self.memory.root)
            with contextlib.closing(open_db(self.path, True)) as db:
                identity = safe_file(self.path)[:2]
                if identity != self.checked:
                    if not db.execute('select 1 from sqlite_master').fetchone():
                        db.execute('pragma journal_mode=wal')
                        db.executescript(SCHEMA)
                        db.execute('insert into meta values(?,?,0)', (FORMAT, key()))
                        db.commit()
                    if db.execute('pragma quick_check').fetchone()[0] != 'ok':
                        raise sqlite3.DatabaseError('index damaged')
                    if db.execute('select format from meta').fetchone()[0] != FORMAT:
                        raise sqlite3.DatabaseError('index schema changed')
                    db.execute("insert into doc_fts(doc_fts) values('integrity-check')")
                    db.commit()
                    self.checked = identity
                yield db

    def quarantine(self):
        # Called only after closing all connections under this instance's writer lock.
        with self.lock:
            directory(self.memory.root)
            target = self.path.with_name(self.path.stem + '-' + key() + '.invalid')
            for suffix in ('', '-wal', '-shm'):
                p = Path(str(self.path) + suffix)
                if p.exists():
                    safe_file(p)
                    p.rename(Path(str(target) + suffix))
            self.checked = None

    def inventory(self):
        history = self.memory.root / 'history'
        directory(history)
        found = {}
        for folder in history.iterdir():
            try:
                directory(folder)
                if not DIALOG.fullmatch(folder.name):
                    raise Conflict('对话号异常')
                for path in folder.glob('*.json'):
                    try:
                        if not SESSION.fullmatch(path.name):
                            raise Conflict('会话号异常')
                        found[path] = stamp(path)
                    except (OSError, ValueError):
                        found[path] = ''
            except (OSError, ValueError):
                found[folder / 'unreadable.json'] = ''
        return found

    def replace(self, db, source, rows):
        previous = {r['ref']: r for r in db.execute(
            'select id,ref,revision,position from documents where source=?', (source,))}
        current = {r[0]: r[1] for r in rows}
        stale = [(r['id'],) for ref, r in previous.items() if current.get(ref) != r['revision']]
        db.executemany('delete from doc_fts where rowid=?', stale)
        db.executemany('delete from documents where id=?', stale)
        moved = [(pos, previous[ref]['id']) for ref, rev, pos, *_ in rows
                 if ref in previous and previous[ref]['revision'] == rev and previous[ref]['position'] != pos]
        db.executemany('update documents set position=-id where id=?', [(i,) for _, i in moved])
        db.executemany('update documents set position=? where id=?', moved)
        for ref, rev, pos, at, role, text in rows:
            if ref in previous and previous[ref]['revision'] == rev:
                continue
            normalized = fold(text)
            row = db.execute('insert into documents values(NULL,?,?,?,?,?,?,?,?)',
                             (source, ref, rev, pos, at, role, text, normalized))
            db.execute('insert into doc_fts(rowid,encoded) values(?,?)', (row.lastrowid, encode(normalized)))

    def sync(self, db):
        found = self.inventory()
        with self.memory.locked() as state:
            active = self.memory.active(state)
            errors = set(state['archive_errors'])
        old = {r['source']: r for r in db.execute('select * from sources')}
        missing = set(old)
        updated = 0
        for path, mark in found.items():
            dialog = path.parent.name
            source = dialog + '/' + path.name
            missing.discard(source)
            if source in old and old[source]['stamp'] == mark and not old[source]['error'] and dialog not in errors:
                continue
            problem = ''
            try:
                if not mark or dialog in errors:
                    raise Conflict('归档不可用')
                rows, skipped = read_archive(path, mark)
                if stamp(path) != mark:
                    raise Conflict('归档变化')
            except (ValueError, KeyError, TypeError, OSError, OverflowError) as exc:
                problem, rows, skipped = type(exc).__name__, [], 0
            if source in old and old[source]['error'] == problem and problem and old[source]['stamp'] == mark:
                continue
            with db:
                self.replace(db, source, rows)
                db.execute('insert or replace into sources values(?,?,?,?,?)',
                           (source, dialog, mark, skipped, problem))
                db.execute('update meta set generation=generation+1')
            updated += 1
        missing.discard('@memory')
        version = digest(['scoped', [[i['id'], i['version'], i['owner']] for i in active]])
        with db:
            for source in missing:
                self.replace(db, source, [])
                db.execute('delete from sources where source=?', (source,))
            if missing:
                db.execute('update meta set generation=generation+1')
            if '@memory' not in old or old['@memory']['stamp'] != version:
                db.execute('create table if not exists memory_scope(ref text primary key, owner text not null)')
                db.execute('delete from memory_scope')
                db.executemany('insert into memory_scope values(?,?)',
                               [('memory:'+v['id'],v['owner']) for v in active])
                self.replace(db, '@memory', [('memory:'+v['id'], v['version'], i, 0, v['scope'], v['text'])
                                            for i, v in enumerate(active)])
                db.execute("insert or replace into sources values('@memory','',?,0,'')", (version,))
                db.execute('update meta set generation=generation+1')
                updated += 1
        sources = [dict(r) for r in db.execute("select * from sources where source!='@memory'")]
        broken = {r['dialog'] for r in sources if r['error']} | errors
        self.problem = 'ArchiveInvalid' if broken else None
        if updated or missing:
            print('AgentsBot index: published=%d unavailable=%d' % (updated, len(broken)), flush=True)
        return sources, errors
