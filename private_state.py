"""Transactional business ledger. Never recreated from the search projection."""
import argparse
import datetime
import contextlib
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from private_index import open_db
from private_memory import Memory, Conflict, atomic, digest, key

SCHEMA = """
CREATE TABLE identity(uuid TEXT PRIMARY KEY, schema_version INTEGER NOT NULL);
CREATE TABLE settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE versions(version TEXT PRIMARY KEY, entry TEXT NOT NULL, metadata TEXT NOT NULL);
CREATE TABLE active(entry TEXT PRIMARY KEY, version TEXT UNIQUE REFERENCES versions);
CREATE TABLE pending(id TEXT PRIMARY KEY, owner TEXT NOT NULL, proposal TEXT NOT NULL);
CREATE TABLE changes(id TEXT PRIMARY KEY, target TEXT, change TEXT NOT NULL);
CREATE TABLE retired(sha TEXT PRIMARY KEY);
CREATE TABLE reviews(dialog TEXT PRIMARY KEY, status TEXT NOT NULL);
CREATE TABLE processed(ref TEXT, revision TEXT, batch TEXT NOT NULL, PRIMARY KEY(ref,revision));
CREATE TABLE runs(batch TEXT PRIMARY KEY, status TEXT NOT NULL, since INTEGER, payload TEXT NOT NULL);
CREATE TABLE delivery(batch TEXT PRIMARY KEY REFERENCES runs, status TEXT NOT NULL,
                      message INTEGER, attempts INTEGER DEFAULT 0, last_try INTEGER DEFAULT 0, error TEXT);
CREATE TABLE baseline(ref TEXT, revision TEXT, PRIMARY KEY(ref,revision));
CREATE INDEX by_status ON runs(status);
"""
FIELDS = ('automatic', 'last_auto', 'archive_errors', 'policy', 'rotation', 'last_global')
DEFAULT_POLICY = dict(enabled=False, mode='all', selected=[], excluded=[], since=0)


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class Ledger(dict):
    """Keep the existing in-lock domain operations; only persist an explicit successful commit."""
    def __init__(self, sql, *, verify_all=False):
        self.sql = sql
        super().__init__(format=2, **{k:json.loads(v) for k,v in sql.execute('select * from settings')})
        self['active'] = {k:json.loads(v) for k,v in sql.execute(
            'select a.entry,v.metadata from active a join versions v on a.version=v.version order by a.rowid')}
        self['pending'] = {i:json.loads(v) for i,v in sql.execute('select id,proposal from pending order by rowid')}
        self['changes'] = [json.loads(r[0]) for r in sql.execute(
            'select change from changes order by rowid desc'+('' if verify_all else ' limit 100'))][::-1]
        self['reviews'] = {k:json.loads(v) for k,v in sql.execute('select * from reviews')}
        self['retired'] = [r[0] for r in sql.execute('select sha from retired')]
        self.before = self.records()

    def records(self):
        return {
            'settings': {k:(pack(self[k]),) for k in (*FIELDS,'profiles') if k in self},
            'active': {k:(v['version'],) for k,v in self['active'].items()},
            'pending': {k:(v['dialog'],pack(v)) for k,v in self['pending'].items()},
            'changes': {v['id']:(v['target'],pack(v)) for v in self['changes']},
            'reviews': {k:(pack(v),) for k,v in self['reviews'].items()},
            'retired': {k:() for k in self['retired']}}

    def persist(self):
        after = self.records()
        editions = list(self['active'].items())
        for change in self['changes']:
            editions.extend((change['target'], change[k]) for k in ('old','new') if change[k])
        for target, item in editions:
            self.sql.execute('insert or ignore into versions values(?,?,?)', (item['version'],target,pack(item)))
        for table, rows in after.items():
            before = self.before[table]
            if table in ('active','pending'):
                column = 'id' if table=='pending' else 'entry'
                self.sql.executemany(f'delete from {table} where {column}=?', [(k,) for k in before.keys()-rows.keys()])
            for k, values in rows.items():
                if before.get(k) == values:
                    continue
                if table == 'changes' and k in before:
                    self.sql.execute('update changes set change=? where id=?', (values[1],k))
                elif table == 'active' and k in before:
                    self.sql.execute('update active set version=? where entry=?', (values[0], k))
                else:
                    placeholders = ','.join('?' for _ in range(len(values)+1))
                    self.sql.execute(f'insert or replace into {table} values({placeholders})', (k,*values))
        self.sql.commit()
        self.before = after


@contextlib.contextmanager
def load(memory, pointer):
    try:
        with contextlib.closing(open_db(memory.root/'state.sqlite')) as sql:
            row = sql.execute('select uuid,schema_version from identity').fetchone()
            if not row or list(row) != [pointer['uuid'], 2] or pointer.get('schema') != 2:
                raise Conflict('私人账本身份或版本不匹配。')
            data = Ledger(sql)
            if 'soul' not in data['active'] or any(k not in data for k in FIELDS):
                raise Conflict('私人账本缺少必要记录。')
            yield data
    except sqlite3.Error as exc:
        raise Conflict('私人账本不可用：'+type(exc).__name__) from None


def old_hosts(memory, *, scoped=False):
    # Old pane hosts have no capability marker. A process listing failure is not proof of absence.
    lines = subprocess.check_output(['ps','-ax','-o','pid=,command='], text=True, timeout=5).splitlines()
    count = 0
    for line in lines:
        pid, _, command = line.strip().partition(' ')
        if '/private_pi.py '+str(memory.root.parent/'dialogs')+'/' in command:
            marker = memory.root/'usage'/('host-'+pid)
            if (not marker.is_file() or marker.read_text() != '2'
                    or scoped and not (marker.parent/('scoped-'+pid)).exists()):
                count += 1
    return count


def backup_index(memory, old):
    # Only index.json is replaced. Editions, history and native sessions are not rewritten.
    day = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime('%Y%m%d')
    base = Path.home()/'Backups/db-snapshots/agentsbot'/(day+'-p1-ledger')
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    path = base/('index-'+key()+'.json')
    atomic(path,old)
    if json.loads(path.read_text())!=old:
        raise Conflict('快照未通过校验，未切换。')
    return path


def create_initial(memory,initial):
    """New installation only: publish the pointer after verifying both identity and data."""
    target = memory.root/'state.sqlite'
    if memory.index.exists() or target.exists():
        raise Conflict('已有记忆账本，不能重新初始化。')
    uuid = key()
    with contextlib.closing(open_db(target,True)) as sql:
        sql.executescript(SCHEMA)
        sql.execute('insert into identity values(?,2)',(uuid,))
        ledger = Ledger(sql)
        ledger.update(initial)
        ledger.update(format=2,policy=DEFAULT_POLICY.copy(),rotation='',last_global='')
        ledger.persist()
        if dict(Ledger(sql))!=dict(ledger) or sql.execute('pragma foreign_key_check').fetchone():
            raise Conflict('新账本未通过校验。')
    return dict(format=2,schema=2,uuid=uuid)


def migrate(memory, confirmation=None):
    with (memory.root/'review.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        with memory.locked() as old:
            if old['format'] != 1:
                return dict(format=2, active=len(old['active']))
            for v in old['active'].values():
                memory.read(v)
            for change in old['changes']:
                for k in ('old','new'):
                    if change[k]:
                        memory.read(change[k])
            plan = dict(format=1, old_hosts=old_hosts(memory),
                        **{k:len(old[k]) for k in ('active','pending','reviews','changes','retired')},
                        reserved=sum(bool(r.get('reserved')) for r in old['reviews'].values()))
            plan['digest'] = digest([old,plan])
            if confirmation is None:
                return plan
            if confirmation != plan['digest'] or plan['old_hosts']:
                raise Conflict('旧版私人进程尚未退出或预览已变，请重新核对。')
            target = memory.root/'state.sqlite'
            if target.exists():
                raise Conflict('已有未发布账本，请先核对，不覆盖。')
            if memory.root == Path.home()/'.agentsbot/brain':
                plan['snapshot'] = str(backup_index(memory,old))
            # The durable pointer is published last. An interrupted preparation never becomes authoritative.
            uuid = key()
            pointer = dict(format=2, schema=2, uuid=uuid)
            with tempfile.TemporaryDirectory(prefix='.prepare-', dir=memory.root) as folder:
                staged = Path(folder)/'state.sqlite'
                with contextlib.closing(open_db(staged, True)) as sql:
                    sql.executescript(SCHEMA)
                    sql.execute('insert into identity values(?,2)',(uuid,))
                    ledger = Ledger(sql)
                    ledger.update(old)
                    ledger.update(format=2, policy=DEFAULT_POLICY.copy(), rotation='', last_global='')
                    for dialog, status in old['reviews'].items():
                        sql.executemany('insert or ignore into processed values(?,?,?)',
                            [('pi:'+dialog+':'+i,'legacy','legacy') for i in status.get('scanned',[])])
                    ledger.persist()
                    reread = Ledger(sql,verify_all=True)
                    if (dict(reread) != dict(ledger) or sql.execute('pragma integrity_check').fetchone()[0]!='ok'
                            or sql.execute('pragma foreign_key_check').fetchone()):
                        raise Conflict('迁移对账不一致，未切换。')
                os.link(staged, target)
                staged.unlink()
                directory_fd = os.open(memory.root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                try:
                    atomic(memory.index, pointer)
                except OSError:
                    if json.loads(memory.index.read_text()) == old:
                        target.rename(staged)
                    raise
                fd = os.open(memory.root, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            return dict(plan, format=2)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='预览私人账本迁移；正式切换前需核对授权、备份和旧进程。')
    parser.add_argument('--activate', metavar='PREVIEW_DIGEST')
    args = parser.parse_args()
    print(json.dumps(migrate(Memory(Path.home()/'.agentsbot/brain'), args.activate)))
