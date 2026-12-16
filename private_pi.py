"""Launch the user's Pi. Keep the assistant's journal and memory separate from work chats."""
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import stat
import socketserver
import subprocess
import sys
import tempfile
import threading

from private_memory import Memory, Conflict, atomic, safe_file, digest
from private_review import archive, archival_text
from private_skills import Skills
import skill_sources
from private_index import ERRORS
import private_recall

HERE = Path(__file__).resolve().parent
ALLOWED = {'busy': 'idle|busy', 'id': '[0-9a-f-]{36}', 'leaf': '[a-zA-Z0-9-]{1,80}',
           'provider': r'[\w.-]{1,150}', 'activity': '[a-z]+(:[0-9]{1,13}){4}', 'request': r'[^\x00-\x1f\x7f]{1,120}'}


def folder(home, dialog):
    if not re.fullmatch('[a-f0-9]{24}', dialog):
        raise ValueError('私人对话编号无效。')
    path = home / '.agentsbot' / 'dialogs' / dialog
    if path.resolve() != path:
        raise ValueError('私人工作区不可使用链接。')
    return path


def command(base, launch_line, account=None):
    if account:
        import account_login
        args = account_login.pi_command(launch_line, account)
    else:
        args = shlex.split(launch_line)
    return [sys.executable, '-B', HERE / 'private_pi.py', base, *args]


def receive(project, uploads, text):
    def stage(match):
        src = Path(match[2])
        if not src.is_relative_to(uploads):
            return match[0]
        if src.resolve() != src or src.parent.parent != uploads or not re.fullmatch(r'\d{8}', src.parent.name):
            raise ValueError('附件路径不可用。')
        with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as incoming:
            info = os.fstat(incoming.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_size > 20*1024*1024):
                raise ValueError('附件已变化。')
            with tempfile.NamedTemporaryFile(dir=project, suffix='-' + src.name, delete=False) as out:
                shutil.copyfileobj(incoming, out)
                return match[1] + '：' + out.name
    return re.sub(r'^(图片|文件)：(/[^\n]+)$', stage, text, flags=re.M)


class Channel(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    child = None
    topic = ''
    ident = ''
    path = None
    leaf = ''

    def verify_request(self, request, address):
        # Darwin SOL_LOCAL / LOCAL_PEERPID: only accept this pane's Pi status and memory calls.
        request.settimeout(15)
        return self.child is not None and request.getsockopt(0, 2) == self.child.pid

    def handle_error(self, request, client_address):
        print('AgentsBot: 本机请求失败。', file=sys.stderr)

    def publish(self, data):
        option, value = data['option'], data['value']
        key = option.removeprefix('@agent-chat-pi-')
        if key == option or not isinstance(value, str):
            raise ValueError('status')
        if key == 'session':
            if value and (Path(value).parent != self.sessions or not re.fullmatch(r'[\w.\-]+\.jsonl', Path(value).name)):
                raise ValueError('session path')
            self.path = Path(value) if value else None
        elif key == 'cwd':
            if value and value != str(self.workspace):
                raise ValueError('workspace')
        elif key not in ALLOWED or value and not re.fullmatch(ALLOWED[key], value):
            raise ValueError('status')
        if key == 'id':
            self.ident = value
            self.path = None
        elif key == 'leaf':
            self.leaf = value
        elif key == 'busy' and value == 'idle' and self.path and self.ident and self.leaf:
            try:
                archive(self.memory, self.dialog, self.path, self.ident, self.leaf)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                with self.memory.locked() as db:
                    db['archive_errors'][self.dialog] = type(exc).__name__
                    self.memory.save(db)
                print('AgentsBot: 归档失败，请检查 /review。', file=sys.stderr)
        subprocess.run(['tmux', 'set-option', '-pq', '-t', os.environ['TMUX_PANE'], '--', option, value],
                       check=True, timeout=3, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)

    def context(self, prompt):
        matches = private_recall.match_topics(self.memory, self.dialog, prompt)
        result = self.memory.select(self.dialog, prompt, self.topic, matches)
        from private_learning import summary
        progress = summary(self.memory,self.dialog)
        if progress and len((result+'\n'+progress).encode())<=16384:
            result += '\n'+progress
        self.topic = ''
        try:
            from task_runtime import Tasks
            return dict(context=result, skills=self.skills.catalog(self.dialog,prompt),
                        learning=Tasks(self.memory).learning(self.dialog)['idle'])
        except ERRORS as exc:
            print('AgentsBot: skill catalog error='+type(exc).__name__, file=sys.stderr)
            return dict(context=result+'\n私人技能库不可用，请明确告知本人。', skills=[])

    def skill(self, req):
        if not self.ident or req['native']!=self.ident or not re.fullmatch(r'[\w.-]+',req['turn']):
            raise Conflict('私人会话已变化。')
        ref = ':'.join(('pi',self.dialog,self.ident,req['turn']))
        if 'source' in req:
            fields = req['source']
            name = fields.get('name')
            if not name and 'edits' not in fields:
                query = fields.get('query','').casefold()
                return dict(items=[r for r in self.skills.sources() if query in
                            (r['name']+' '+r['description']).casefold()])
            source = self.skills.source(name,edits=fields.get('edits'),base=fields.get('base'))
            origin = source['origin']
            return dict(name=name,base=source['id'],kind=origin['kind'],path=origin['paths'][0],
                        mirrors=origin['paths'][1:],text=skill_sources.document(source),
                        note='已保存并回读，按项目规则验证。' if fields.get('edits') else '当前原件')
        text = archival_text(dict(content=req['text']))
        revision = digest([ref,req['at'],'user',text]) if text else None
        if 'event' in req:
            problem = self.memory.root/'usage'/'skill-record-error'
            try:
                self.skills.record(ref=ref,revision=revision,**req['event'])
            except ERRORS as exc:
                atomic(problem,dict(code=type(exc).__name__))
                raise
            problem.unlink(missing_ok=True)
            return {}
        if not text:
            raise Conflict('本轮消息不能归档，请单独用简短文字提议。')
        evidence = [dict(role='user',ref=ref,revision=revision)]
        spec = req['spec']
        reason = spec.pop('reason')
        base = spec.pop('base',None)
        share = spec.pop('share', False)
        owner = '' if share else self.dialog
        if base:
            prior = self.skills.version(base)
            if prior['owner'] not in ('',self.dialog):
                raise Conflict('技能不属于当前话题。')
            owner = prior['owner']
        elif skill_sources.resolve(self.skills.home,spec.get('name')):
            owner = ''  # propose against the actual original, never shadow it by accident
        files = spec.pop('files',None)
        if files is not None:
            spec['files'] = {f['path']:f['text'] for f in files}
            if len(spec['files'])!=len(files):
                raise Conflict('附件重名。')
        else:
            spec['files'] = self.skills.version(base)['spec']['files'] if base else {}
        v = self.skills.propose(spec,reason,evidence,base,live=True,owner=owner)
        kind = v['origin']['kind'] if v['origin'] else '私人'
        return dict(note='已提交'+kind+'技能待审 '+v['name']+'，请在 /skills 查看、对照和批准；尚未生效。')

    def controls(self,req):
        from private_controls import execute
        if not self.ident or self.ident!=req.get('native') or not re.fullmatch(r'[\w.-]+',req['turn']):
            raise Conflict('话题已切换。')
        op = req['body'].get('op')
        if op not in ('list','profiles') and (not (req.get('instruction') or '').strip() or req['instruction'] not in req['text']):
            raise Conflict('请依据本人本轮委托。')
        nonce = [self.ident,req['turn'],req['body'].get('goal')]
        return execute(self.memory,self.dialog,req['body'],nonce=nonce)

    def suggest(self, payload):
        if (not self.ident or not isinstance(payload, dict) or not isinstance(payload.get('target', ''), str)
                or set(payload) - {'scope', 'text', 'target', 'expires','share'}):
            raise ValueError('invalid proposal')
        try:
            self.memory.propose(self.dialog, '私人对话 · ' + self.ident[:8], owner='' if payload.pop('share',False) else None, **payload)
            return {'note': '已提议，等待本人用 /memory 审核；尚未生效。'}
        except Conflict as exc:
            return {'note': str(exc)}


class Request(http.server.BaseHTTPRequestHandler):
    def address_string(self):
        return 'local'

    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            length = int(self.headers['Content-Length'])
            if not 0 < length <= 64 * 1024 * 1024:
                raise ValueError('request size')
            data = json.loads(self.rfile.read(length))
            response = {}
            if self.path == '/status':
                self.server.publish(data)
            elif self.path == '/propose':
                response = self.server.suggest(data)
            elif self.path == '/topic':
                if not re.fullmatch(r'[\w-]{1,32}', data['topic']):
                    raise ValueError('topic')
                self.server.topic = data['topic']
                response = {'note': '本次模型请求将优先带入匹配的有效专题。'}
            elif self.path == '/context':
                response = self.server.context(data['prompt'])
            elif self.path == '/history':
                response = private_recall.tool(self.server.memory, self.server.dialog, data)
            elif self.path=='/compact':
                if self.server.ident!=data['native'] or self.server.leaf!=data['leaf']:
                    response = dict(ready=False)
                else:
                    response = private_recall.request(self.server.memory,'compact',self.server.dialog,data,3)
            elif self.path=='/controls':
                try:
                    response = self.server.controls(data)
                except Conflict as exc:
                    response = dict(error=str(exc))
                except ERRORS as exc:
                    response = dict(error='未确认结果：'+type(exc).__name__+'，请回读。')
            elif self.path == '/skill':
                try:
                    response = self.server.skill(data)
                except Conflict as exc:
                    response = dict(error=str(exc))
                except ERRORS as exc:
                    response = dict(error='技能操作失败：'+type(exc).__name__+'，请回读原件。')
            elif self.path == '/memory':
                response = self.server.memory.lookup(self.server.dialog, data.get('query', ''), data.get('content', False))
            else:
                raise ValueError('unknown request')
        except (KeyError, ValueError, TypeError, subprocess.SubprocessError):
            self.send_error(400)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode())


def launch(host, base, *command):
    host.dialog = base.name
    host.memory = Memory(base.parent.parent / 'brain')
    if not re.fullmatch('[a-f0-9]{24}', host.dialog) or base != folder(Path.home(), host.dialog):
        raise ValueError('dialog identity')
    with host.memory.locked() as db:
        host.memory.active(db,host.dialog)
    host.skills = Skills(host.memory)
    if not host.skills.root.exists():
        host.skills.initialize()
    from task_runtime import Tasks
    Tasks(host.memory).enroll([host.dialog])
    work, sessions = base / 'project', base / 'sessions'
    host.workspace, host.sessions = work, sessions
    for path in (base, work, sessions):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.resolve() != path or path.stat().st_uid != os.getuid():
            raise ValueError('invalid workspace')
    # Inherit the same login environment, tools, skills, MCP and project trust policy as a work Pi.
    args = [*command, '--extension', HERE / 'private-pi.ts', '--session-dir', sessions]
    marker = host.memory.root / 'usage' / ('host-'+str(os.getpid()))
    scoped = marker.parent/('scoped-'+str(os.getpid()))
    atomic(scoped,1)
    atomic(marker, 2)
    host.child = subprocess.Popen(args, env=dict(os.environ, AB_SOCKET=host.server_address), cwd=work)
    threading.Thread(target=host.serve_forever, daemon=True).start()
    try:
        return host.child.wait()
    finally:
        if host.child.poll() is None:
            host.child.terminate()
        marker.unlink(missing_ok=True)
        scoped.unlink(missing_ok=True)
        host.shutdown()


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir='/private/tmp', prefix='ab.') as run:
        with Channel(run + '/pi', Request) as host:
            return launch(host, Path(sys.argv[1]), *sys.argv[2:])


if __name__ == '__main__':
    sys.exit(main())
