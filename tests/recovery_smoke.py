"""Optional offline integration check: real tmux, Codex/Pi, Agent Chat HTTP and Telegram worker.
Run with python3 tests/recovery_smoke.py codex (or pi). No user's data directory or real model.
Append commands to exercise the native command menu and compaction in an isolated test transcript.
"""
from concurrent.futures import ThreadPoolExecutor
import datetime
import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from telegram_fake import TOKEN, FakeTelegram

calls = []
pending = threading.Event()


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        calls.append(self.path)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.server.pause:
            pending.set()
            time.sleep(30)
            return
        key = str(len(calls))
        if self.path.endswith('completions'):
            tool = b'EXERCISE-READ' in request and b'fixture_read' not in request
            if b'fixture_read' in request:
                time.sleep(5)  # allow both web and Telegram watchers to observe the tool completing
            answer = 'QUEUED-ANSWER' if b'QUEUED-FOLLOWUP' in request else 'TEST-SUMMARY'
            for finish in (False, True):
                delta = {} if finish else dict(role='assistant', content=answer)
                if tool and not finish:
                    delta = dict(role='assistant', tool_calls=[dict(type='function', id='fixture_read', index=0,
                                 function=dict(name='read', arguments=json.dumps({'path': 'offline-fixture.txt'})))])
                data = dict(id='a', object='chat.completion.chunk', created=1, model='demo', choices=[
                    dict(index=0, delta=delta, finish_reason=('tool_calls' if tool else 'stop') if finish else None)])
                self.wfile.write(('data: ' + json.dumps(data) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')
            return
        item = {'type': 'message', 'id': 'msg_' + key, 'role': 'assistant', 'status': 'completed', 'phase': 'final_answer',
                'content': [{'type': 'output_text', 'text': 'OFFLINE-FINISH-' + key}]}
        for kind, payload in [('response.created', {'response': {'id': 'resp_' + key}}),
                              ('response.output_item.done', {'item': item}),
                              ('response.completed', {'response': {'id': 'resp_' + key, 'output': [item],
                                'usage': {'input_tokens': 4, 'output_tokens': 4, 'total_tokens': 8}}})]:
            self.wfile.write(('event: ' + kind + '\ndata: ' + json.dumps(dict(type=kind, **payload)) + '\n\n').encode())


def wait(check, what, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.2)
    raise AssertionError('timeout: ' + what)


def start(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(agent, root):
    tmux, exe = shutil.which('tmux'), shutil.which(agent)
    assert agent in ('codex', 'pi') and exe and tmux
    home = root / 'home'
    home.mkdir()
    (home / '.codex').mkdir()
    os.chdir(home)
    env = dict(HOME=str(home), PATH=os.environ['PATH'], LANG='en_US.UTF-8', TERM='xterm-256color',
               ZDOTDIR=str(home), CODEX_HOME=str(home / '.codex'), PI_CODING_AGENT_DIR=str(home / '.pi/agent'))
    os.environ.clear()
    os.environ.update(env)
    wrapper = root / 'isolated-tmux'
    config = root / 'tmux.conf'
    config.write_text('set -gw remain-on-exit failed\n')
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([tmux, '-S', str(root / 'sock'), '-f', str(config)]) + ' "$@"\n')
    wrapper.chmod(0o700)
    os.environ['AGENT_CHAT_TMUX'] = str(wrapper)
    import server
    import telegram_api
    import telegram_bridge
    import recovery

    fixture = start(ThreadingHTTPServer(('127.0.0.1', 0), Model))
    fixture.pause = False
    web = start(ThreadingHTTPServer(('127.0.0.1', 0), server.Handler))
    fake = FakeTelegram()
    cookie = 'agent_chat=' + server.new_login(False)
    telegram_bridge.WATCH_SECONDS = .4
    telegram_bridge.ADOPT_AFTER = 120
    client = telegram_api.Client(TOKEN, None, host='127.0.0.1', port=fake.port, secure=False)
    bridge = server.bridge = telegram_bridge.Bridge(server, client, 42)
    thread, name = 770, 'sample'

    def api(body=None, path='/api/recovery'):
        conn = http.client.HTTPConnection(*web.server_address, timeout=28)
        conn.request('GET' if body is None else 'POST', '/api/sessions' if body is None else path,
                     body=json.dumps(body) if body else None,
                     headers={'Cookie': cookie, 'X-Agent-Chat': '1', 'Content-Type': 'application/json'})
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def alive():
        return any(s['name'] == name for s in server.list_sessions())

    def kill():
        server.tmux('kill-session', '-t', '=' + name)
        time.sleep(.4)

    def first_turn(prompt):
        server.create_session('codex', name)
        time.sleep(1.5)
        assert not server.find_session(name)['dead']
        wait(lambda: 'Ask Codex to do anything' in server.screen(name), 'editor ready')
        server.send_text(name, prompt)
        wait(lambda: 'OFFLINE-FINISH' in server.capture(name), 'local response')
        time.sleep(.6)
        return next(p for p in (home / '.codex/sessions').rglob('*.jsonl') if prompt in p.read_text())

    commands = 'commands' in sys.argv
    try:
        if agent == 'pi':
            folder = home / '.pi/agent/sessions/--demo--'
            folder.mkdir(parents=True)
            for i, title in enumerate(('OLDER-TEST-A', 'NEWER-TEST-B')):
                sid = str(uuid.uuid4())
                ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
                lines = [dict(type='session', id=sid, version=3, timestamp=ts, cwd=str(home)),
                         dict(type='message', id='ef123456', parentId=None, timestamp=ts,
                              message=dict(role='user', content=[dict(type='text', text=title)], timestamp=1)),
                         dict(type='message', id='abcdef01', parentId='ef123456', timestamp=ts,
                              message=dict(role='assistant', content=[dict(type='text', text='answer-' + title)],
                                           stopReason='stop', provider='demo', model='demo', timestamp=2,
                                           usage=dict(input=2, output=2, totalTokens=4, cacheRead=0, cacheWrite=0,
                                                      cost=dict(input=0, output=0, cacheRead=0, cacheWrite=0, total=0))))]
                if commands:
                    for _ in range(5):
                        for it in lines[1:3]:
                            msg = it['message'].copy()
                            if msg['role'] == 'assistant':
                                msg['usage'] = dict(msg['usage'], input=9000, output=5000, totalTokens=14000)
                            lines.append(dict(it, id=uuid.uuid4().hex[:8], parentId=lines[-1]['id'], message=msg))
                path = folder / ('sample_' + sid + '.jsonl')
                path.write_text(''.join(json.dumps(line) + '\n' for line in lines))
                if not i:
                    original = path
            cmd = shlex.join([exe, '--offline', '--no-extensions', '--no-approve', '--no-mcp',
                              '--no-tools', '--no-context-files', '--tui-mode', 'regular'])
            if commands:
                (home / '.pi/agent/settings.json').write_text(json.dumps({'compaction': {'keepRecentTokens': 5}}))
                provider = dict(baseUrl=f'http://127.0.0.1:{fixture.server_port}/v1', api='openai-completions',
                                apiKey='offline', models=[dict(id='demo', name='Demo', contextWindow=128000, maxTokens=8000)])
                (home / '.pi/agent/models.json').write_text(json.dumps(dict(providers=dict(demo=provider))))
                (home / 'offline-fixture.txt').write_text('SENSITIVE-FIXTURE')
                cmd = cmd.replace('--no-tools', '--tools read') + ' --provider demo --model demo'
            server.AGENTS['pi']['command'] = cmd + ' --session ' + shlex.quote(str(original))
            server.create_session('pi', name)
            server.AGENTS['pi']['command'] = cmd
            time.sleep(2)
            assert not server.find_session(name)['dead']
            wait(lambda: 'OLDER-TEST-A' in server.capture(name), 'Pi older history')
        else:
            args = [exe, '--sandbox', 'read-only', '--no-alt-screen', '--model', 'gpt-6.3-astra',
                    '-c', 'model_reasoning_effort=low']
            for k, v in {'model_provider': 'offline', 'model_providers.offline.name': 'Fixture',
                         'model_providers.offline.base_url': 'http://127.0.0.1:%d/v1' % fixture.server_port,
                         'model_providers.offline.wire_api': 'responses', 'check_for_update_on_startup': False}.items():
                args += ['-c', k + '=' + json.dumps(v)]
            server.AGENTS['codex']['command'] = shlex.join(args)
            original = first_turn('OLDER-TEST-A')
        row = server.find_session(name)
        bridge.bind(thread, name, row['created'], agent, 'Fixture')
        bound = bridge.topic(thread)
        poller = threading.Thread(target=bridge.start, daemon=True)
        poller.start()
        wait(lambda: bound.get('anchor'), 'bind native ID', 8)
        assert bound['anchor']['id'] in original.name
        if commands:
            def sent(label):
                return any(label in msg.get('text', '') for msg in fake.sent('sendMessage', thread))

            fake.message('/commands@fake_bot', thread=thread)
            wait(lambda: sent('/compact'), 'commands')
            if agent == 'pi':
                fake.message('/session', thread=thread)
                wait(lambda: sent('共 12 条消息'), 'stats')
                assert str(home) not in str(fake.sent('sendMessage', thread))
            row = api()[1]['sessions'][0]
            req = dict(run=row['run'], binding=row['binding'], command='compact')
            url = '/api/sessions/sample/native'
            code, data = api(req, url)
            assert code == 200 and 'confirm' in data, data
            req['confirm'] = data['confirm']
            if agent == 'pi':
                fake.message('/compact', thread=thread)
                wait(lambda: sent('确认压缩'), 'confirm offered')
                key = next(b['callback_data'] for p in fake.sent('sendMessage', thread)
                           for b in fake.buttons(p) if b['text'] == '确认压缩')
                fake.press(key, thread=thread)
                fake.press(key, thread=thread)
                wait(lambda: sent('核实上下文压缩完成'), 'compacted')
            else:
                code, data = api(req, url)
                assert code == 200 and '核实上下文压缩完成' in data['notice'], data
            assert api(req, url)[0] == 409
            assert sum(json.loads(l)['type'] in ('compacted', 'compaction') for l in original.read_text().splitlines()) == 1
            if agent == 'pi':
                server.send_text(name, 'EXERCISE-READ')
                wait(lambda: '已结束 1 步' in api()[1]['sessions'][0].get('activity', ''), 'tool activity on web')
                wait(lambda: sent('⏳ 运行中'), 'simple progress on Telegram')
                assert 'SENSITIVE-FIXTURE' not in str(fake.sent('sendMessage', thread))
                # Queue a follow-up during the first response: Pi stays busy across the two finals.
                server.send_text(name, 'QUEUED-FOLLOWUP')
                wait(lambda: sent('QUEUED-ANSWER'), 'follow-up answer', 25)
                updates = [m['text'] for m in fake.sent('sendMessage', thread) + fake.sent('editMessageText')
                           if m.get('text', '').startswith('⏳')]
                assert updates and all(re.fullmatch(r'⏳ 运行中(?: · \d+秒)?', t) for t in updates), updates
                answers = [m['text'] for m in fake.sent('sendMessage', thread) if not m['text'].startswith('⏳')]
                assert answers[-2:] == ['TEST-SUMMARY', 'QUEUED-ANSWER'], answers
                assert not any('SENSITIVE-FIXTURE' in text or 'answer-OLDER-' in text for text in answers)
                print('verified tool aggregation and two ordered final answers')
            print('verified CLI commands; single compaction; stale confirmation refused')
            return
        if agent == 'codex':
            fixture.pause = True
            server.send_text(name, 'INTERRUPTED-REQUEST')
            assert pending.wait(6)
            wait(lambda: bound['anchor']['state'] == 'open', 'confirmed open turn', 8)
        kill()
        wait(lambda: bound['phase'] == 'offline', 'detached')
        assert not fake.sent('deleteForumTopic')
        if agent == 'codex':
            fixture.pause = False
            newer = first_turn('NEWER-TEST-B')
            kill()
        count = len(calls)
        status, data = api()
        card = data['recoveries'][0]
        print('offline', status, list(card['actions']), flush=True)
        assert status == 200 and 'resume' in card['actions'] and str(home) not in json.dumps(data)
        assert ('continue' in card['actions']) == (agent == 'codex')
        request = dict(id=card['id'], action='resume')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(api, [request, request]))
        assert sorted(result[0] for result in results) == [200, 409], results
        assert api(request)[0] == 409
        assert bound['phase'] == 'active' and bound['anchor']['id'] in original.name
        assert 'OLDER-TEST-A' in server.capture(name) and 'NEWER-TEST-B' not in server.capture(name)
        assert not fake.sent('createForumTopic') and not fake.sent('deleteForumTopic')
        assert len(calls) == count
        assert bound['last_reply'] and bound['last_reply'] == bound['restored_reply']
        assert api()[1]['sessions'][0]['reply']['history']
        assert list(server.completed_replies().values()) == [None]
        print('restored correct history, stale action rejected, no model request or repeated badge', flush=True)
        if agent == 'codex':
            status, data = api()
            assert len(data['sessions']) == 1 and data['sessions'][0]['state'] == 'idle'
            card = data['recoveries'][0]
            button = fake.wait(lambda: next((b['callback_data'] for m in fake.sent('editMessageText') + fake.sent('sendMessage')
                                             for b in fake.buttons(m) if b['text'] == '继续任务'), None), what='continue button')
            fake.press(button, thread=thread)
            fake.press(button, thread=thread)
            wait(lambda: recovery.CONTINUE in original.read_text(), 'one continuation')
            wait(lambda: not bound.get('sending') and bound['anchor']['state'] == 'done', 'completed continuation')
            assert api(dict(id=card['id'], action='continue'))[0] == 409
            assert recovery.CONTINUE not in newer.read_text()
            assert len(calls) == count + 1, len(calls) - count
            print('continuation delivered once to A; B unchanged', flush=True)
            # An entirely new outage: the combined button restores and sends, without a second click.
            fixture.pause = True
            pending.clear()
            server.send_text(name, 'SECOND-INTERRUPTION')
            assert pending.wait(6)
            wait(lambda: bound['anchor']['state'] == 'open', 'second open turn')
            kill()
            fixture.pause = False
            wait(lambda: bound['phase'] == 'offline', 'second disconnect')
            count = len(calls)
            card = api()[1]['recoveries'][0]
            assert card['actions']['continue'] == '恢复并继续任务'
            request = dict(id=card['id'], action='continue')
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(api, [request, request]))
            assert sorted(result[0] for result in results) == [200, 409], results
            wait(lambda: bound['anchor']['state'] == 'done', 'combined action completed')
            assert len(calls) == count + 1
            print('combined action, concurrent requests: 1 restore, 1 continuation', flush=True)
        if agent == 'codex':
            server.bridge = telegram_bridge.Channels(server, bridge)
            before, saved = len(calls), bound.copy()
            fake.message('/restart',thread=thread)
            wait(lambda: bound.get('upgrading'), 'swap in flight')
            assert len(calls)==before
            fake.message('DURING-UPGRADE',thread=thread)
            wait(lambda: any('升级完成' in m['text'] for m in fake.sent('editMessageText')), 'restart summary', 35)
            wait(lambda: any(f'OFFLINE-FINISH-{before+1}' in m['text'] for m in fake.sent('sendMessage',thread)), 'first new answer')
            assert bound['phase']=='active' and bound['run']!=saved['run'] and bound['last_reply']!=saved['last_reply']
            assert all(bound['anchor'][k]==saved['anchor'][k] for k in ('id','model','effort','cwd'))
            assert len(calls)==before+1 and 'DURING-UPGRADE' in original.read_text() and 'DURING-UPGRADE' not in newer.read_text()
            print('global restart: Codex same topic, ID, model, effort and one new input during swap',flush=True)
        # Web closure and reopen: same native history, no replay.
        current = next(s for s in api()[1]['sessions'] if s['name']==bound['session'])
        count = len(calls)
        res = api(dict(run=current['run'],binding=current['binding'],confirm=current['name']),
                  '/api/sessions/'+current['name']+'/kill')
        assert res[0]==200 and bound['closed'],res
        archived = bridge.conversations.cards()
        assert len(archived)==1 and archived[0]['available']
        old_id = archived[0]['id']
        status, reopened = api(dict(id=old_id,action='reopen'))
        assert status==200 and reopened.get('name'),reopened
        assert api(dict(id=old_id,action='reopen'))[0]==409
        assert not bridge.conversations.cards()
        t = bridge.web_topic(server.find_session(reopened['name']))
        assert t['anchor']['id'] in original.name and len(calls)==count
        assert bridge.thread_for(t)!=thread and len(fake.sent('createForumTopic'))==1
        print('web close + archive reopened with original identity, one new topic, no replay',flush=True)
        if agent=='codex':
            # Boot with only the journal and a message waiting at Telegram, no tmux server.
            reopened_id = bridge.thread_for(t)
            bridge.stopped.set()
            poller.join(4)
            assert not poller.is_alive()
            subprocess.run([wrapper,'kill-server'],check=True)
            wait(lambda: not server.list_sessions(), 'tmux gone')
            before = len(fake.sent('createForumTopic'))
            fake.message('AFTER-REBOOT-CODEX',thread=reopened_id)
            bridge = server.bridge = telegram_bridge.Bridge(server, client, 42)
            threading.Thread(target=bridge.start, daemon=True).start()
            wait(lambda: 'AFTER-REBOOT-CODEX' in original.read_text(),'new input after cold boot',30)
            wait(lambda: bridge.topic(reopened_id)['phase']=='active' and len(calls)==count+1, 'automatic once')
            wait(lambda: any(f'OFFLINE-FINISH-{count+1}' in m['text'] for m in fake.sent('sendMessage',reopened_id)), 'new reply after boot')
            assert len(calls)==count+1 and before==len(fake.sent('createForumTopic'))
            assert 'AFTER-REBOOT-CODEX' not in newer.read_text()
            print('cold bridge + empty tmux: one original thread, one new Codex request and one answer',flush=True)
    except Exception:
        if alive():
            print('isolated terminal tail:', server.capture(name).replace(str(home), '<fixture>')[-1500:])
        raise
    finally:
        bridge.stopped.set()
        subprocess.run([wrapper, 'kill-server'], capture_output=True)
        fake.close()
        client.close()
        web.shutdown()
        fixture.shutdown()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='ar-', dir='/tmp') as tmp:
        main(sys.argv[1], Path(tmp).resolve())
