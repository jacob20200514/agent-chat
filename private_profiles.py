"""Private Pi defaults; the running dialog's model remains in its native session."""
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import private_accounts

from private_memory import Conflict

DEFAULT_MODEL = 'gpt-6.3-astra'
LEVELS = ('off','minimal','low','medium','high','xhigh','max')


def node_command(script='private_model.mjs'):
    node, pi = shutil.which('node'), shutil.which('pi')
    if not node or not pi:
        # launchd does not inherit the interactive fnm PATH.
        paths = subprocess.run(['zsh','-ic','whence -p node pi'], capture_output=True,
                               text=True,timeout=8,check=True).stdout.strip().splitlines()
        if len(paths)!=2:
            raise Conflict('找不到 Pi 运行环境。')
        node,pi = paths
    return [str(Path(node).resolve()),Path(__file__).with_name(script),Path(pi).resolve().parents[2]]


def unpack(value):
    model,sep,level = value.rpartition(':')
    if not sep:  # already reserved pre-profile reviews
        model,level = value,'low'
    provider,sep,ident = model.partition('/')
    if not sep:
        provider,ident = 'openai-codex',provider
    if level not in LEVELS or not re.fullmatch(r'[\w.-]+',provider) or not re.fullmatch(r'[\w./-]+',ident):
        raise Conflict('模型或思考档位无效。')
    return dict(provider=provider,id=ident,reasoning=level)


def available(value,account=None):
    try:
        cmd = node_command()
        if account:
            cmd = [*cmd,account,sys.executable]
        result = subprocess.run(cmd,input=json.dumps(dict(**unpack(value),check=True)),
                                text=True,capture_output=True,timeout=8,check=True)
        return json.loads(result.stdout.strip().splitlines()[-1]) is True
    except (OSError,subprocess.SubprocessError,ValueError,IndexError):
        raise Conflict('本机 Pi 模型目录核验失败，未修改。') from None


def initial(memory):
    cfg = memory.root.parent.parent/'.agent-chat/agents.json'
    command = json.loads(cfg.read_text()).get('pi',{}).get('private_command','') if cfg.exists() else ''
    args = shlex.split(command)
    def flag(name,default):
        return args[args.index(name)+1] if name in args else default
    provider = flag('--provider','openai-codex')
    model = (provider+'/' if provider!='openai-codex' else '')+flag('--model',DEFAULT_MODEL)
    return dict(daily=model+':'+flag('--thinking','low'),light='',revision=0)


def view(memory):
    with memory.locked() as db:
        return db.get('profiles') or initial(memory)


def selected(db, memory, slot='daily'):
    profiles = db.get('profiles') or initial(memory)
    return profiles[slot] or profiles['daily']


def chosen(memory, slot='daily'):
    info = view(memory)
    return info[slot] or info['daily']


def change(memory, req):
    before = view(memory)
    slot = req.get('slot')
    if slot not in ('daily','light') or req.get('revision')!=before['revision']:
        raise Conflict('配置已变化，请重新查看。')
    if req.get('clear') and slot=='light':
        value = ''
    else:
        model,level = (before[slot] or before['daily']).rsplit(':',1)
        model,level = req.get('model',model),req.get('effort',level)
        if not isinstance(model,str) or level not in LEVELS:
            raise Conflict('模型或档位无效。')
        value = model.removeprefix('openai-codex/')+':'+level
        unpack(value)
        if not available(value,private_accounts.preference(memory,None)):
            raise Conflict('当前 Pi 登录不可用或不支持该模型和档位，未修改。')
    with memory.locked() as db:
        if (db.get('profiles') or initial(memory))!=before:
            raise Conflict('配置已变化，未覆盖。')
        db['profiles'] = dict(before,**{slot:value},revision=before['revision']+1,
                              custom=slot=='daily' or before.get('custom',False))
        memory.save(db)
    actual = view(memory)
    if actual!=db['profiles']:
        raise Conflict('配置回读不一致，请刷新。')
    return actual


def launch(memory, command):
    info = view(memory)
    if not info.get('custom'):
        return command
    spec = unpack(info['daily'])
    base = re.sub(r' --(?:provider|model|thinking)(?: |=)[\w./:-]+(?= |$)','',command)
    return base+' --provider {provider} --model {id} --thinking {reasoning}'.format(**spec)
