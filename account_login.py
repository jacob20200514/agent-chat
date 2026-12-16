"""Opt-in private pairing: original Pi & Codex stay where they are. B has two independent official grants."""
import base64
from contextlib import contextmanager, nullcontext
import ctypes as c
import fcntl
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

import model_catalogs
import private_accounts as pa
from private_memory import Conflict, Memory
from private_profiles import chosen, node_command, unpack


@contextmanager
def serial(memory):
    with (memory.root/'account.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield


def vault(generation,value=None,*,create=False,keychain=None):
    """SecKeychain APIs keep bytes out of argv, environment, browser, and files. Never prompt from a worker."""
    api = c.CDLL('/System/Library/Frameworks/Security.framework/Security')
    cf = c.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    def ok(code):
        if code:
            raise OSError(code,'钥匙串不可用')
    service,account = b'agentsbot-private-pi',('B:'+str(generation)).encode()
    args = (keychain,len(service),service,len(account),account)
    size,data,item = c.c_uint32(),c.c_void_p(),c.c_void_p()
    allowed = c.c_ubyte()
    ok(api.SecKeychainGetUserInteractionAllowed(c.byref(allowed)))
    ok(api.SecKeychainSetUserInteractionAllowed(False))
    try:
        if create:
            buf = json.dumps(value).encode()
            ok(api.SecKeychainAddGenericPassword(*args,len(buf),buf,None))
            return
        ok(api.SecKeychainFindGenericPassword(*args,c.byref(size),c.byref(data),c.byref(item)))
        try:
            if value is None:
                return json.loads(c.string_at(data,size.value))
            buf = json.dumps(value).encode()
            ok(api.SecKeychainItemModifyAttributesAndData(item,None,len(buf),buf))
        finally:
            api.SecKeychainItemFreeContent(None,data)
            cf.CFRelease(item)
    finally:
        ok(api.SecKeychainSetUserInteractionAllowed(allowed))


def identity(value,slot,generation):
    # Match the provider's workspace claim and Codex account/read's human, not an email.
    if not isinstance(value,dict) or value.get('type')!='oauth' or not value.get('refresh'):
        raise Conflict('Pi 授权不可用。')
    access = value.get('access')
    parts = access.split('.') if isinstance(access,str) else []
    if len(parts)!=3:
        raise Conflict('无法确认 Pi 登录身份。')
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1]+'==='))['https://api.openai.com/auth']
    except (KeyError,ValueError,TypeError):
        raise Conflict('无法确认 Pi 授权声明。') from None
    if not isinstance(claims,dict):
        raise Conflict('无法确认 Pi 授权声明。')
    user = pa.fingerprint(claims.get('chatgpt_user_id') or claims.get('user_id'))
    owner = pa.fingerprint(claims.get('chatgpt_account_id'))
    if not user or not owner or owner!=pa.fingerprint(value.get('accountId')):
        raise Conflict('无法确认 Pi 账号和工作区。')
    return pa.Binding(slot,generation,user,owner,'codex')


def read(memory,slot,generation):
    if slot=='A':
        return json.loads((memory.root.parent.parent/'.pi/agent/auth.json').read_text())['openai-codex']
    with serial(memory):
        return vault(generation)


def cli(memory,slot,generation):
    if slot=='A':
        return 'codex'
    folder = memory.root.parent/'accounts'/('B-'+str(generation))
    if folder.resolve()!=folder or not folder.is_dir() or (folder/'auth.json').exists():
        raise Conflict('独立 Codex 目录不可用。')
    return shlex.join(['env','-u','CODEX_API_KEY','-u','OPENAI_API_KEY','-u','CODEX_ACCESS_TOKEN',
                       'CODEX_HOME='+str(folder),'codex','-c','cli_auth_credentials_store="keyring"'])


def codex_home_dir(home,ref):
    if isinstance(ref,str) and ref.startswith('B:') and ref[2:].isdigit():
        return home/'.agentsbot/accounts'/('B-'+ref[2:])
    return home/'.codex'


def prepare_codex_home(home,folder):
    """Share user config/skills/rules with isolated B CODEX_HOME without touching auth or sqlite DBs."""
    source = home/'.codex'
    for name in ('config.toml','AGENTS.md','skills','rules'):
        src,dst = source/name,folder/name
        if src.exists() and not dst.exists() and not dst.is_symlink():
            try:
                dst.symlink_to(src)
            except OSError:
                pass


def codex_command(memory,base_command,ref):
    if not ref or not ref.startswith('B:'):
        return base_command
    generation = int(ref.split(':',1)[1])
    cli(memory,'B',generation)
    folder = memory.root.parent/'accounts'/('B-'+str(generation))
    prepare_codex_home(memory.root.parent.parent,folder)
    prefix = 'unset CODEX_API_KEY OPENAI_API_KEY CODEX_ACCESS_TOKEN; export CODEX_HOME='+shlex.quote(str(folder))+'; '
    import re
    patched, count = re.subn(r'(^|[\s;&|])(codex)(\s|$)',r'\1\2 -c cli_auth_credentials_store="keyring"\3',base_command,count=1)
    if not count:
        raise Conflict('双账号只支持标准 Codex 启动配置。')
    return prefix+patched


def pi_command(launch_line,account):
    args = shlex.split(launch_line)
    if not args or Path(args[0]).name!='pi':
        raise Conflict('双账号只支持原生 Pi 启动配置。')
    return [*node_command('account_terminal.mjs'),account,sys.executable,*args[1:]]


def snapshot(memory,binding,spec,now):
    slot,generation = binding.slot,binding.generation
    command = cli(memory,slot,generation)
    def matches():
        return identity(read(memory,slot,generation),slot,generation)==binding
    if not matches():
        return pa.Report(binding,now,'stale')
    with model_catalogs.codex_server(command,memory.root.parent,'额度') as (send,result):
        def rpc(i,method,**params):
            send(dict(method=method,id=i,params=params))
            return result(i)
        login = rpc(1,'account/read',refreshToken=False)
        if not isinstance(login,dict) or not isinstance(login.get('account'),dict) or login['account'].get('type')!='chatgpt':
            return pa.Report(binding,now,'login')
        data = rpc(2,'account/rateLimits/read',excludeResetCreditDetails=True)
        if not isinstance(data,dict):
            return pa.Report(binding,now,'unknown')
        if (pa.fingerprint(login.get('userId'))!=binding.user or
                pa.fingerprint(data.get('accountId'))!=binding.owner):
            return pa.Report(binding,now,'stale')
        selection = unpack(spec)
        cursor = None
        supported = False
        i = 3
        while True:
            page = rpc(i,'model/list',includeHidden=False,cursor=cursor)
            if not isinstance(page,dict) or not isinstance(page.get('data'),list):
                return pa.Report(binding,now,'unknown')
            supported = any(isinstance(row,dict) and row.get('model')==selection['id'] and
                any(e['reasoningEffort']==selection['reasoning'] for e in row['supportedReasoningEfforts'])
                for row in page['data'])
            cursor = page.get('nextCursor')
            if supported or not cursor:
                break
            i += 1
        if not supported or selection['provider']!='openai-codex':
            return pa.Report(binding,now,'unsupported')
        again = rpc(i+1,'account/read',refreshToken=False)
        if (not isinstance(again,dict) or again.get('userId')!=login['userId'] or
                not isinstance(again.get('account'),dict) or again['account'].get('type')!='chatgpt' or not matches()):
            return pa.Report(binding,now,'stale')
    return pa.interpret(binding,login['userId'],data,now)


def verify_url(url):
    parsed = urlsplit(url)
    if parsed.scheme!='https' or parsed.hostname!='auth.openai.com':
        raise Conflict('无法确认官方授权地址。')
    return url


def browse(url):
    # Kept for backward compatibility; remote Device Code login does not open a browser on the server.
    return verify_url(url)


def login_codex(memory,generation,on_code=None):
    command = cli(memory,'B',generation)+' app-server --listen stdio://'
    with model_catalogs.catalog_process(command,memory.root.parent,'Codex','登录',timeout=600) as (send,result,stream):
        send(dict(id=0,method='initialize',params=dict(clientInfo=model_catalogs.CLIENT)))
        result(0)
        send(dict(method='initialized'))
        send(dict(id=1,method='account/login/start',params=dict(type='chatgptDeviceCode')))
        start = result(1)
        url = verify_url(start.get('verificationUrl') or start.get('authUrl') or '')
        code = str(start.get('userCode') or '').strip()
        if not code:
            raise Conflict('Codex 未返回设备码。')
        if on_code:
            on_code(url,code)
        for msg in stream:
            p = msg.get('params') or {}
            if msg.get('method')=='account/login/completed' and p.get('loginId')==start['loginId']:
                if p.get('success') is True:
                    return
                break
        raise Conflict('Codex 登录未完成。')


def login_pi(on_code=None):
    with subprocess.Popen([*node_command('account_runtime.mjs'),'login'],stdin=subprocess.DEVNULL,
                          env=dict(os.environ,PI_OAUTH_CALLBACK_HOST='127.0.0.1'),
                          stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
        try:
            lines = model_catalogs.messages(proc.stdout,time.monotonic()+600,'Pi','登录')
            first = next(lines)
            url = verify_url(first.get('url') or '')
            code = str(first.get('code') or '').strip()
            if not code:
                raise Conflict('Pi 未返回设备码。')
            if on_code:
                on_code(url,code)
            value = next(lines)['grant']
            if proc.wait(timeout=5):
                raise Conflict('Pi 登录未完成。')
            return value
        finally:
            if proc.poll() is None:
                proc.terminate()


_guard = threading.Lock()
_state = dict(running=False,stage='',note='',url='',code='')
_listeners = []


def _emit(**fields):
    with _guard:
        _state.update(fields)
        snap = dict(_state)
        callbacks = list(_listeners)
        if not snap['running']:
            _listeners.clear()
    for cb in callbacks:
        try:
            cb(snap)
        except Exception:
            pass


def start(memory,*,on_update=None):
    with _guard:
        if _state['running']:
            if on_update and on_update not in _listeners:
                _listeners.append(on_update)
            return dict(_state)
        with memory.locked() as db:
            if db['format']!=2 or db.get('accounts',{}).get('slots'):
                raise Conflict('请先核对现有绑定。')
            # Reserve a fresh keychain namespace before starting login. An interrupted
            # or rejected pairing must not overwrite a prior grant on the next attempt.
            revision = db.get('accounts',{}).get('revision',0)+1
            pa.set_value(db.sql,'accounts',dict(revision=revision,slots={}))
            db.sql.commit()
        _listeners.clear()
        if on_update:
            _listeners.append(on_update)
        _state.update(running=True,stage='check_a',note='正在核验账号 A 并申请设备码…',url='',code='')
        threading.Thread(target=pair,args=(memory,revision),daemon=True,name='account-login').start()
        return dict(_state)


def status():
    with _guard:
        return dict(_state)


def pair(memory,revision):
    stage = '核验 A 的登录、额度和模型'
    note = ''
    done_stage = 'error'
    try:
        spec = chosen(memory)
        generation = revision+1
        a = identity(read(memory,'A',generation),'A',generation)
        if snapshot(memory,a,spec,int(time.time())).status not in ('available','exhausted'):
            raise Conflict('A')
        stage = 'Codex 设备码授权 B'
        folder = memory.root.parent/'accounts'/('B-'+str(generation))
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        login_codex(memory,generation,on_code=lambda u,c: _emit(
            stage='codex',url=u,code=c,
            note='第 1/2 步（Codex 授权 B）：请在手机或电脑浏览器打开下方链接，登录账号 B 并输入设备码（不用退出 A）。'))
        stage = 'Pi 设备码授权 B'
        _emit(stage='pi_wait',url='',code='',note='✅ Codex 已授权！正在申请第 2/2 步（Pi）设备码…')
        value = login_pi(on_code=lambda u,c: _emit(
            stage='pi',url=u,code=c,
            note='✅ Codex 已授权！第 2/2 步（Pi 授权 B）：打开下方链接，继续用同一个账号 B 输入新设备码。'))
        b = identity(value,'B',generation)
        stage = '确认两份独立身份'
        if a.user==b.user or a.owner==b.owner:
            raise Conflict('duplicate')
        stage = '独立钥匙串写入与回读'
        with serial(memory):
            vault(generation,value,create=True)
            if vault(generation)!=value:
                raise Conflict('keychain')
        stage = '核对 B 的身份、窗口和模型'
        if (snapshot(memory,b,spec,int(time.time())).status not in ('available','exhausted') or
                identity(read(memory,'A',generation),'A',generation)!=a):
            raise Conflict('B')
        with serial(memory):
            pa.publish(memory,{'A':a,'B':b},revision)
        done_stage = 'done'
        note = '✅ 账号 A、B 已核验完成。现在可以直接在「额度」或 /account 中一键切换全站账号。'
        print('AgentsBot accounts: paired=1 verified=2',flush=True)
    except (OSError,RuntimeError,KeyError,TypeError,ValueError,subprocess.SubprocessError,StopIteration) as exc:
        note = stage+'未完成，未启用双账号。请核对登录。'
        print('AgentsBot accounts: paired=0 stage='+stage+' error='+type(exc).__name__,flush=True)
    finally:
        _emit(running=False,stage=done_stage,note=note,url='',code='')


def exchange(memory,ref,op):
    # Parent and child communicate over anonymous pipes. Nothing sensitive goes through the TUI.
    if not stat.S_ISSOCK(os.fstat(3).st_mode):
        raise Conflict('pipe')
    # Inspect only the ledger for a request. A's native refresh must not queue behind B's vault.
    with os.fdopen(3,'r+b',buffering=0) as channel,(nullcontext() if op=='inspect' else serial(memory)):
        def send(data):
            channel.write(json.dumps(data).encode()+b'\n')
        binding = pa.bindings(memory).get(ref[0])
        if not binding or binding.ref!=ref:
            raise Conflict('stale')
        if op=='inspect':
            send(dict(user=binding.user,owner=binding.owner))
            return
        if binding.slot!='B' or op not in ('read','modify'):
            raise Conflict('operation')
        value = vault(binding.generation)
        if identity(value,'B',binding.generation)!=binding:
            raise Conflict('identity')
        send(value)
        if op=='modify':
            updated = json.loads(channel.readline())
            if updated is not None:
                if identity(updated,'B',binding.generation)!=binding:
                    raise Conflict('identity')
                vault(binding.generation,updated)
                if vault(binding.generation)!=updated:
                    raise Conflict('keychain')


if __name__=='__main__':
    try:
        exchange(Memory(Path.home()/'.agentsbot/brain'),*sys.argv[1:])
    except (OSError,KeyError,ValueError,TypeError,IndexError):
        sys.exit(1)
