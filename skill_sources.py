"""Resolve existing native/public SKILL.md files, not another installation of their contents."""
import contextlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

from private_memory import Conflict

PUBLIC = '.agents/library/skills'
NATIVE = '.pi/agent/skills'
SHARED = '.agents/skills'
ROOTS = {PUBLIC:'公共', NATIVE:'Pi 专属', SHARED:'共享入口'}
# A skill is documentation, not a memory. Local paths and discussion of credential fields
# are normal there. Do not journal actual credential material.
CREDENTIAL = re.compile(r'(?i)(?:[0-9]{5,16}:[\w-]{30,}|\b(?:sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[\w-]{10,}'
                        r'|\beyJ[\w-]{12,}\.[\w-]+\.|-----BEGIN [^-\n]*PRIVATE KEY|://[^/\s]+:[^/\s]+@'
                        r'|\bBearer\s+[\w.+/=-]{12,}|(?<!%)\b(?:api[_-]?key|password|secret|token|cookie|authorization)'
                        r'\s*[:=]\s*["\x27]?[a-z0-9_+./=-]+|(?:密码|密钥|私钥|授权码|验证码)\s*[:=：是]\s*[a-z0-9_+./=-]+)')
HEADER = re.compile(r'\A---\r?\n(.*?)^---[ \t]*\r?\n',re.M|re.S)
DESCRIPTION = re.compile(r'^(description:[ \t]*)([^\r\n]+)',re.M)


def resolve(home, name):
    if not isinstance(name,str) or not re.fullmatch(r'[\w-][\w.-]*',name):
        raise Conflict('请使用技能目录名。')
    for root,kind in ROOTS.items():
        folder = home/root/name
        path = folder/'SKILL.md'
        if not path.is_file():
            if folder.is_symlink() or path.is_symlink():
                raise Conflict('技能入口失效，请先核对原件。')
            continue
        real = path.resolve(strict=True)
        targets = [real]
        # Only a registered mirror of this exact source. A same-named router is not a mirror.
        plan = home/'.agents/library/library.json'
        if root==PUBLIC and plan.exists():
            for src,dst in json.loads(plan.read_text()).get('mirrors',{}).items():
                if (home/src/'SKILL.md').resolve()==real:
                    mirror = (home/dst/'SKILL.md').resolve()
                    if mirror not in targets:
                        targets.append(mirror)
        return dict(kind=kind,paths=[str(p) for p in targets])


def unquote(value):
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        return json.loads(value)
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''","'")
    return value


def parse(name, origin, text, cases):
    head = HEADER.match(text)
    match = DESCRIPTION.search(head[1]) if head else None
    ident = re.search(r'^name:[ \t]*([^\r\n]+)',head[1],re.M) if head else None
    if not match or not ident or unquote(ident[1])!=name or not text[head.end():].strip():
        raise Conflict('原件名称、说明或正文不完整，请核对 SKILL.md。')
    desc = unquote(match[2])
    if not isinstance(desc,str) or not desc.strip() or CREDENTIAL.search(text) or '\0' in text:
        raise Conflict('技能说明为空、含敏感信息或格式异常。')
    return dict(name=name,description=desc,body=text[head.end():],files={},cases=cases,
                origin=dict(origin,header=head[0]))


def inventory(home, skip):
    names = {p.parent.name for root in ROOTS for p in (home/root).glob('*/SKILL.md')}
    items = []
    for name in sorted(names-skip):
        try:
            origin = resolve(home,name)
            if not origin:
                continue
            path = Path(origin['paths'][0])
            head = HEADER.match(path.read_text())
            field = DESCRIPTION.search(head[1]) if head else None
            description = unquote(field[2]) if field else ''
            if not isinstance(description,str) or CREDENTIAL.search(description):
                description = ''
            items.append(dict(name=name,kind=origin['kind'],description=description,path=str(path)))
        except (OSError,ValueError):
            items.append(dict(name=name,kind='待核对',description='入口或说明无法读取'))
    return items


def document(v):
    return v['origin']['header']+v['spec']['body']


def candidate(v, spec):
    if spec['files']:
        raise Conflict('技能说明修改不覆盖配套文件。脚本按本人的要求用原生编辑工具直接改准版。')
    header = v['origin']['header']
    if spec['description']!=v['spec']['description']:
        header = DESCRIPTION.sub(lambda m:m[1]+json.dumps(spec['description'],ensure_ascii=False),header,count=1)
    return parse(v['name'],v['origin'],header+spec['body'],spec['cases'])


def edited(before, changes):
    if not isinstance(changes,list) or not changes:
        raise Conflict('请给出要修改的原文和新内容。')
    spans = []
    for change in changes:
        old,new = change['oldText'],change['newText']
        if not old or not isinstance(new,str) or before.count(old)!=1:
            raise Conflict('原文已变化或匹配不唯一，请重新读取再修改。')
        start = before.index(old)
        spans.append((start,start+len(old),new))
    result = before
    limit = len(before)
    for start,end,new in sorted(spans,reverse=True):
        if end>limit:
            raise Conflict('修改范围重叠。')
        result = result[:start]+new+result[end:]
        limit = start
    return result


def check(home, v):
    origin = resolve(home,v['name'])
    if not origin or any(origin[k]!=v['origin'][k] for k in origin):
        raise Conflict('技能来源已变，请重新打开原件。')
    return origin


def replace(path, expected, content):
    mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fchmod(f.fileno(),mode)
            os.fsync(f.fileno())
            if path.is_symlink() or path.resolve()!=path or path.read_bytes()!=expected:
                raise Conflict('原件已变化，不覆盖其他修改。')
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)


def audit(home, source):
    # Only the installed library manager knows its placements and local fingerprints.
    tool = home/'.agents/library/sync_library.py'
    if not tool.is_file():
        return
    registry = home/'.local/state/agent-chat/library.json'
    local = Path(NATIVE)/source['name']
    args = ['--check']
    try:
        if (source['origin']['kind']==ROOTS[NATIVE] and registry.exists()
                and str(local) in json.loads(registry.read_text())):
            args = ['--local',str(home/local)]
        subprocess.run([sys.executable,'-IB',str(tool),*args],check=True,capture_output=True,
                       env=dict(os.environ,HOME=str(home)),timeout=3)
    except (OSError,ValueError,subprocess.SubprocessError) as exc:
        raise Conflict('原件已保存并回读，公共库核对未通过（'+type(exc).__name__+'），请检查登记状态，不要重复写入。') from None


@contextlib.contextmanager
def publish(home, old, new):
    # Keep the compensation alive through the SQLite commit. Never overwrite a later writer.
    origin = check(home,old)
    check(home,new)
    before,after = document(old).encode(),document(new).encode()
    paths = [Path(p) for p in origin['paths']]
    if any(path.read_bytes()!=before for path in paths):
        raise Conflict('原件或登记镜像已变化，请先查看最新内容。')
    with contextlib.ExitStack() as rollback:
        if before!=after:
            for path in paths:
                replace(path,before,after)
                rollback.callback(replace,path,after,before)
            check(home,new)
            if any(p.read_bytes()!=after for p in paths):
                raise Conflict('技能写后回读不一致。')
        yield
        rollback.pop_all()
    if before!=after:
        audit(home,new)
