"""Private bindings and read-only reports. A report never authorizes a model request."""
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import subprocess
import threading

import model_catalogs
from private_memory import Conflict


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True)
class Binding:
    slot: str
    generation: int
    user: str   # fingerprint of the verified execution identity
    owner: str  # fingerprint of the verified execution workspace, never a display label
    scope: str

    @property
    def ref(self):
        return f'{self.slot}:{self.generation}'


@dataclass(frozen=True)
class Report:
    binding: Binding
    observed: int
    status: str
    windows: tuple = ()
    reset: int | None = None


def observe(binding, current, command, cwd, now):
    """Read one already selected login. Do not stitch together two different login generations."""
    if current() != binding:
        return Report(binding, now, 'stale')
    _, user, data = model_catalogs.codex_limits(command, cwd)
    if current() != binding:
        return Report(binding, now, 'stale')
    return interpret(binding, user, data, now)


def interpret(binding, user, data, now):
    if data is None:
        return Report(binding, now, 'login')
    unknown = Report(binding, now, 'unknown')
    if (not binding.user or fingerprint(user) != binding.user or not isinstance(data, dict)
            or not binding.owner or fingerprint(data.get('accountId')) != binding.owner):
        return unknown
    buckets = data.get('rateLimitsByLimitId')
    if buckets is not None and not isinstance(buckets, dict):
        return unknown
    limits = data.get('rateLimits') if buckets is None else buckets.get(binding.scope)
    if not isinstance(limits, dict) or limits.get('limitId') != binding.scope:
        return unknown
    rows = [limits[k] for k in ('primary', 'secondary') if limits.get(k) is not None]
    if not rows or not all(isinstance(row, dict) for row in rows):
        return unknown
    windows = tuple(model_catalogs.usage_windows(limits))
    if (len(rows) != len(windows) or any(not 0 <= w['used'] <= 100 or w['minutes'] <= 0 for w in windows)
            or len({w['minutes'] for w in windows}) != len(windows)):
        return unknown
    for window in windows:
        if type(window['reset_at']) is not int:
            window['reset_at'] = None
    # In the Codex protocol null permission is not recovery, even when a window looks empty.
    allowed = data.get('ordinaryUsageAllowed')
    full = [w['reset_at'] for w in windows if w['used'] == 100]
    if limits.get('spendControlReached') or limits.get('rateLimitReachedType') not in (None, 'rate_limit_reached'):
        return unknown
    if allowed is True and not full and not limits.get('rateLimitReachedType'):
        return Report(binding, now, 'available', windows)
    if allowed is False and full:
        reset = max(full) if all(type(t) is int and now < t < now + 366*86400 for t in full) else None
        return Report(binding, now, 'exhausted', windows, reset)
    return Report(binding, now, 'unknown', windows)


class DisplayCache:
    """Coalesce read-only views, never authorizations. One independent lock per login."""
    def __init__(self):
        self.locks = {slot: threading.Lock() for slot in ('A', 'B')}
        self.last = {}

    def view(self, binding, current, command, cwd, now):
        with self.locks[binding.slot]:
            cached = self.last.get(binding.slot)
            if cached and cached.binding == binding and 0 <= now - cached.observed < 30:
                if current() != binding:
                    return Report(binding, now, 'stale')
                return deepcopy(cached)
            report = observe(binding, current, command, cwd, now)
            if report.status != 'stale':
                self.last[binding.slot] = deepcopy(report)
            return report


def shared_wait(first, second):
    """Display-only: both exhausted and earliest estimated reset, not a dispatch decision."""
    a, b = first.binding, second.binding
    if ({a.slot, b.slot} != {'A', 'B'} or a.scope != b.scope or a.owner == b.owner or a.user == b.user
            or first.status != 'exhausted' or second.status != 'exhausted'):
        return False, None
    return True, min(first.reset, second.reset) if first.reset and second.reset else None


def bindings(memory):
    with memory.locked() as db:
        return {k:Binding(**v) for k,v in db.get('accounts',{}).get('slots',{}).items()}


def set_value(sql,name,value):
    sql.execute('insert or replace into settings values(?,?)',(name,json.dumps(value)))


def publish(memory,pair,revision):
    a,b = pair['A'],pair['B']
    if (a.slot!='A' or b.slot!='B' or not a.user or not b.user or a.user==b.user
            or not a.owner or not b.owner or a.owner==b.owner or a.scope!=b.scope or a.scope!='codex'
            or a.generation!=revision+1 or b.generation!=revision+1):
        raise Conflict('不能确认两个独立账号、工作区和额度范围。')
    with memory.locked() as db:
        if db['format']!=2 or db.get('accounts',{}).get('revision',0)!=revision:
            raise Conflict('账号登记状态已变化。')
        db.sql.execute('begin immediate')
        set_value(db.sql,'accounts',dict(revision=revision+1,active='A',slots={s:asdict(x) for s,x in pair.items()}))
        db.sql.commit()


def revoke(memory,revision):
    from account_login import serial
    with serial(memory),memory.locked() as db:
        if db.get('accounts',{}).get('revision')!=revision:
            raise Conflict('账号登记状态已变化。')
        db.sql.execute('begin immediate')
        set_value(db.sql,'accounts',dict(revision=revision+1,slots={}))
        db.sql.execute("delete from settings where name like 'account:%'")
        db.sql.commit()


def unbind(memory):
    from account_login import serial
    with serial(memory),memory.locked() as db:
        accounts = db.get('accounts',{})
        if not accounts.get('slots'):
            raise Conflict('当前未绑定双账号。')
        revision = accounts.get('revision',0)+1
        db.sql.execute('begin immediate')
        set_value(db.sql,'accounts',dict(revision=revision,slots={}))
        db.sql.execute("delete from settings where name like 'account:%'")
        db.sql.commit()
        return revision


def active_slot_in(db):
    accounts = db.get('accounts',{})
    slots = accounts.get('slots',{})
    if not slots:
        return None
    slot = accounts.get('active','A')
    return slot if slot in slots else ('A' if 'A' in slots else next(iter(slots)))


def active_slot(memory):
    with memory.locked() as db:
        return active_slot_in(db)


def active_ref(memory):
    with memory.locked() as db:
        slot = active_slot_in(db)
        if not slot:
            return None
        return Binding(**db['accounts']['slots'][slot]).ref


def active_ref_if_exists(home):
    from private_memory import Memory
    root = home/'.agentsbot/brain'
    if not (root/'state.sqlite').exists():
        return None
    try:
        return active_ref(Memory(root))
    except (OSError,ValueError,TypeError,KeyError):
        return None


def switch_all(memory,slot):
    if slot not in ('A','B'):
        raise Conflict('请选择账号 A 或 B。')
    with memory.locked() as db:
        accounts = db.get('accounts',{})
        slots = accounts.get('slots',{})
        if slot not in slots:
            raise Conflict('双账号尚未配对或已变更，请刷新。')
        updated = dict(accounts,active=slot)
        db.sql.execute('begin immediate')
        set_value(db.sql,'accounts',updated)
        db.sql.execute("delete from settings where name like 'account:%'")
        db.sql.commit()
        return Binding(**slots[slot]).ref


def ref_for(db,dialog):
    slots = db.get('accounts',{}).get('slots',{})
    if not slots:
        return None
    valid = {Binding(**v).ref for v in slots.values()}
    pref = db.get('account:'+str(dialog))
    if pref and pref in valid:
        return pref
    slot = active_slot_in(db)
    return Binding(**slots[slot]).ref if slot else None


def preference(memory,dialog):
    with memory.locked() as db:
        return ref_for(db,dialog)


def remember(memory,dialog,ref):
    with memory.locked() as db:
        if ref not in [Binding(**v).ref for v in db['accounts']['slots'].values()]:
            raise Conflict('账号已变更，未保存话题偏好。')
        if db.get('account:'+dialog)==ref:
            return
        set_value(db.sql,'account:'+dialog,ref)
        db.sql.commit()


def check(memory,binding,spec,now):
    from account_login import snapshot
    if bindings(memory).get(binding.slot)!=binding:
        return Report(binding,now,'stale')
    try:
        report = snapshot(memory,binding,spec,now)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        report = Report(binding,now,'unknown')
    if bindings(memory).get(binding.slot)!=binding:
        return Report(binding,now,'stale')
    return report
