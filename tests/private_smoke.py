"""Real Pi, login resources and tmux in a disposable HOME with synthetic upstreams."""
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from http.server import ThreadingHTTPServer

from recovery_smoke import wait, start
from telegram_fake import FakeTelegram, TOKEN

SOURCE = Path(__file__).resolve().parents[1]


def main(root, *, paired=None):
    home, app = root / 'home', root / 'app'
    home.mkdir()
    app.mkdir()
    for pat in ('*.py', '*.ts', '*.mjs', 'models.json'):
        for f in SOURCE.glob(pat):
            shutil.copyfile(f, app / f.name)
    # Only advance the 31-minute extension timer in this copied fixture.
    extension = app/'private-pi.ts'
    timer = extension.read_text()
    assert timer.count('31*60*1000')==1
    extension.write_text(timer.replace('31*60*1000','4500'))
    # Exercise actual discovery. Neither the user's login nor a production provider is used.
    agent = home / '.pi/agent'
    (agent / 'extensions').mkdir(parents=True)
    (agent / 'AGENTS.md').write_text('NATIVE_USER_RULE_26')
    skill = home / '.agents/skills/fixture'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('---\nname: fixture\ndescription: SKILL_RESOURCE_348\n---\nfixture')
    if not paired:
        shutil.copyfile(SOURCE / 'tests/private_provider.ts', agent / 'extensions/provider.ts')
    (agent / 'extensions/status.ts').symlink_to(app / 'pi-session-status.ts')
    mcp = dict(command=sys.executable, args=['-I', '-B', str(SOURCE / 'tests/private_mcp.py')], exposure='direct')
    (agent / 'mcp.json').write_text(json.dumps(dict(mcpServers=dict(proof=mcp))))
    os.chdir(home)
    mux = shutil.which('tmux')
    wrapper = root / 'isolated-tmux'
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([mux, '-S', str(root / 'socket'), '-f', '/dev/null']) + ' "$@"\n')
    wrapper.chmod(0o700)
    env = dict(HOME=str(home), ZDOTDIR=str(home), PATH=os.environ['PATH'], LANG='en_US.UTF-8',
               TERM='xterm-256color', AGENT_CHAT_TMUX=str(wrapper), PI_OFFLINE='1',
               TEST_PROVIDER=str(SOURCE / 'tests/private_fixture.py'), TEST_PYTHON=sys.executable)
    os.environ.clear()
    os.environ.update(env)
    (home / '.agent-chat').mkdir(mode=0o700)
    pi = 'pi --tui-mode regular --provider openai-codex --model gpt-6.3-astra --thinking '
    (home / '.agent-chat/agents.json').write_text(json.dumps({
        'pi': {'command': pi+'xhigh', 'private_command': pi+'low'}}))
    sys.path.insert(0, str(app))
    import server
    import recovery
    import telegram_api
    import telegram_bridge
    import quota_resume
    alerts = []
    reset = [0]
    def usage(*unused):
        if not reset[0]:
            reset[0] = int(time.time())+2
        return 'fixture',[dict(used=100 if time.time()<reset[0] else 2,minutes=300,reset_at=reset[0])]
    quota_resume.read = usage
    quota_resume.notify = lambda *args: alerts.append(args) or 'fixture-receipt'
    from bot_channels import Channels
    assert server.ROOT == app
    def model_status(target):
        status = server.find_session(target)
        server.update_agent_status(status, server.screen(target))
        return status['model'], status['effort']
    from private_memory import Memory
    (home / '.agentsbot').mkdir(mode=0o700)
    brain = Memory(home / '.agentsbot/brain')
    brain.initialize(transactional=bool(paired))
    if paired:
        paired.prepare(app,brain,telegram_bridge)
    seed = agent/'skills/experience-library'
    seed.mkdir(parents=True)
    (seed/'SKILL.md').write_text('---\nname: experience-library\ndescription: 检索文章\n---\n查原文')
    (seed/'lookup.py').write_text('print(17)')
    voice = agent/'skills/demo-voice'
    voice.mkdir()
    (voice/'SKILL.md').write_text('---\nname: demo-voice\ndescription: 测试语音\n---\n旧的测试流程')
    (voice/'voice.py').write_text('untouched')
    public = home/'.agents/library/skills'
    public.mkdir(parents=True)
    (public/'fixture').symlink_to(skill)
    # Pi treats even an empty ancestor skills directory as a project trust request.
    shared_skills = home / '.agentsbot/.agents/skills'
    shared_skills.mkdir(parents=True)
    server.tmux('new-session', '-d', '-s', 'anchor', '/bin/sleep', '300')
    server.tmux('set-option', '-g', 'remain-on-exit', 'failed')
    telegram_bridge.WATCH_SECONDS = .25
    telegram_bridge.ADOPT_AFTER = .4
    telegram_bridge.ADOPT_EVERY = .5
    telegram_bridge.BATCH_QUIET = .1
    bots = [FakeTelegram(1), FakeTelegram(2)]
    bridges = [telegram_bridge.Bridge(server, telegram_api.Client(TOKEN, None, host='127.0.0.1', port=fake.port, secure=False),
                                      42, private=bool(i), expected_id=i+1) for i, fake in enumerate(bots)]
    main_bot, bot = bots
    business, assistant = bridges
    server.bridge = Channels(server, business)
    server.bridge.personal = assistant
    web = start(ThreadingHTTPServer(('127.0.0.1', 0), server.Handler))
    cookie = 'agent_chat=' + server.new_login(False)

    def api(body=None, path='/api/sessions'):
        conn = http.client.HTTPConnection(*web.server_address, timeout=24)
        conn.request('POST' if body is not None else 'GET', path,
                     body=json.dumps(body) if body is not None else None,
                     headers={'Cookie': cookie, 'X-Agent-Chat': '1', 'Content-Type': 'application/json'})
        response = conn.getresponse()
        data = json.loads(response.read())
        conn.close()
        assert response.status == 200, data
        return data

    def traces():
        return [json.loads(line) for line in (home / 'trace').read_text().splitlines()]

    def delivered(label):
        return [m for m in bot.sent('sendMessage') if label in m.get('text', '')]
    try:
        import threading
        for b in bridges:
            threading.Thread(target=b.start, daemon=True).start()
            assert b.verified.wait(3)
        wait(lambda: all('adopt_since' in b.state for b in bridges), 'discover')
        name = api(dict(agent='assistant', nickname='开发验收'))['name']
        wait(lambda: assistant.state['topics'], 'private topic')
        bound = next(iter(assistant.state['topics'].values()))
        thread = assistant.thread_for(bound)
        assert bound['session'] == name
        assert not business.state['topics'] and not any(r['name'] == name for r in business.host.list_sessions())
        assert shared_skills.is_dir() and not (agent / 'trust.json').exists()
        print('created private assistant via HTTP with empty ancestor skills; no trust saved', flush=True)
        row = server.find_session(name)
        assert row['private'] and row['native_pi'] and row['agent'] == 'pi'
        assert model_status(name) == ('gpt-6.3-astra', 'low'), model_status(name)
        print('web private: Astra 6.3 Light', flush=True)
        assert server.tmux('display-message', '-p', '-t', server.target(name), '#{alternate_on}').strip() == '0'
        if paired:
            return paired.verify(home,brain,server,assistant,bound,thread,bot,api,traces,alerts)
        bot.message('/agent', thread=thread)
        wait(lambda: delivered('本机文件'), 'native capability help')
        work = Path(row['project'])
        (work / 'demo.py').write_text('def add(x,y):return x-y\n')
        test = work / 'test_demo.py'
        script = 'from demo import add\nassert add(4,8)==12\nprint("SUM-12")'
        test.write_text(script)
        check = [sys.executable, '-B', test]
        red = subprocess.run(check, cwd=work, capture_output=True)
        assert red.returncode == 1 and b'AssertionError' in red.stderr
        (work / 'check.py').write_text((SOURCE / 'tests/private_boundary.py').read_text())
        for f in ['approved','approvals','settings']:
            (home / f).write_text('original')
        external = home / 'external-project'
        external.mkdir()
        jobs = home / 'job'
        jobs.write_text(json.dumps([['memory_propose', {'scope':'USER', 'text':'AB-APPROVED-PREFERENCE'}], ['read', {'path': 'demo.py'}],
                                    ['edit', {'path': 'demo.py', 'oldText': 'x-y', 'newText': 'x+y'}],
                                    ['bash', {'command': f'python3 -B test_demo.py && python3 -B check.py {web.server_port}'}]]))
        time.sleep(.35)
        bot.message('Test module A', thread=thread)
        wait(lambda: 'FIXTURE-PASSED' in server.screen(name), 'complete')
        wait(lambda: recovery.pi_identity(server, name)[4] == 'idle', 'idle')
        for f in ['approved','approvals','settings']:
            assert (home / f).read_text() == 'original'
        assert test.read_text() == script and subprocess.check_output(check, cwd=work).strip() == b'SUM-12'
        assert (external / 'report.txt').read_text() == 'outside project works'
        for expected in ('NATIVE_HOME_OK', 'LOCAL_NETWORK_OK', 'SIDE_CHANNEL_DENIED'):
            assert expected in server.screen(name), expected
        assert server.pi_editor_text(server.screen(name)) == ''
        wait(lambda: delivered('FIXTURE-PASSED'), 'private reply')
        assert not any('FIXTURE-PASSED' in str(m) for m in main_bot.sent('sendMessage'))
        item = recovery.capture(server, home, row, server.screen(name))
        assert item and item['dialog'] == row['dialog'] and item['state'] == 'done', item
        print('red 1 -> SUM-12; native home, external writes, local HTTP and dedicated status socket; attested history', flush=True)
        turns = [json.loads(line) for line in (home / 'trace').read_text().splitlines()]
        assert len(turns) == 5
        for resource in ('NATIVE_USER_RULE_26', 'SKILL_RESOURCE_348', 'mcp__proof__sample', 'memory_read'):
            assert resource in str(turns[0]['context']['messages'][0]), resource
        for turn in turns:
            sections = turn['context']['messages'][0]['sections']
            assert '私人助手背景' in sections['agentsbot'] and 'AB-APPROVED' not in sections['agentsbot']
        assert brain.preview(row['dialog'])['pending'], 'tool proposal missing'
        print('host injects approved context on every model call; pending does not enter system prompt')
        import private_review
        summary = private_review.preview(brain, row['dialog'])
        assert summary['count'] == 2 and not summary['problem'], summary

        def action(target, endpoint, **fields):
            live = server.find_session(target)
            return api(dict(run=live['run'], binding=server.bridge.web_binding(live), **fields),
                       '/api/sessions/' + target + '/' + endpoint)

        def answer(target, text, source='web'):
            count = len(delivered('FIXTURE-PASSED'))
            if source == 'web':
                action(target, 'send', text=text)
            else:
                server.send_text(target, text)
            wait(lambda: len(delivered('FIXTURE-PASSED')) > count, 'answer ' + text)
            wait(lambda: recovery.pi_identity(server, target)[4] == 'idle', 'end turn')
            return traces()[-1]

        before_search = len(traces())
        bot.message('/history Test module', thread=thread)
        wait(lambda: delivered('私人归档'), 'history card')
        web_rows = action(name, 'history', query='Test module', author='user')['items']
        assert len(web_rows)==1 and web_rows[0]['text']=='Test module A', web_rows
        assert len(traces()) == before_search
        print('private web + Telegram search: same user words, no model calls', flush=True)

        def injected(turn):
            return turn['context']['messages'][0]['sections']['agentsbot']

        jobs.write_text(json.dumps([['memory_read', {}], ['mcp__proof__sample', {}]]))
        inventory = answer(name, 'check inventory')['context']['messages']
        assert 'MCP_SAMPLE_91' in str(inventory[-1])
        counts = json.loads(inventory[-3]['content'][0]['text'])
        assert counts['scopes']['SOUL']['count'] == 1 and counts['scopes']['USER']['bytes'] == 0
        assert counts['bytes'] > 0 and len(counts['entries']) == 1
        print('global AGENTS.md, skill, extension, MCP call, memory inventory passed', flush=True)
        wait(lambda: delivered('待审核'), 'telegram offered proposal')
        jobs.write_text(json.dumps([['history_search', {'query':'Test module', 'mode':'exact'}]]))
        past = answer(name, '回顾上次测试')['context']['messages'][-1]
        assert json.loads(past['content'][0]['text'])['items'][0]['ref'] == web_rows[0]['ref']
        assert any('看原话' in b['text'] for b in bot.buttons(delivered('FIXTURE-PASSED')[-1]))
        print('private Pi used real history tool and returned verified citation', flush=True)
        from test_unified_search import library
        library(home)
        expected = action(name,'history',query='碧螺春',corpus='knowledge')['items'][0]
        assert 'demo.md' in expected['label']
        bot.message('/kb 碧螺春',thread=thread)
        wait(lambda: delivered('demo.md'), 'knowledge card')
        from private_skills import Skills
        skills = Skills(brain)
        asset, = skills.catalog()
        section = traces()[0]['context']['messages'][0]['sections']['skills']
        assert section.count('<name>experience-library</name>')==1 and asset['path'] in section
        jobs.write_text(json.dumps([['read',dict(path=asset['path'])],
                                    ['bash',dict(command='python3 -B '+asset['scripts'][0])],
                                    ['private_search', {'query':'碧螺春','corpus':'knowledge','mode':'exact'}]]))
        result = answer(name,'查一篇资料')['context']['messages'][-1]
        assert json.loads(result['content'][0]['text'])['items'][0]['ref']==expected['ref']
        assert any('看资料' in b['text'] for b in bot.buttons(delivered('FIXTURE-PASSED')[-1]))
        print('unified retrieval: Telegram, HTTP, real Pi and current-turn source agree',flush=True)
        assert [e['kind'] for e in skills.events()]==['search','script','read'], skills.events()
        assert all(e['ok'] and not e['rating'] for e in skills.events())
        from test_private_skills import SPEC, GOOD
        jobs.write_text(json.dumps([['skill_propose',dict(SPEC,files=[],reason='补充核对步骤')]]))
        proposal_message = answer(name,'把整理笔记学成技能')['context']['messages'][-1]
        assert '待审' in str(proposal_message),proposal_message
        proposal_id = next(i['id'] for i in skills.list() if i['name']=='notes')
        skills_url = '/api/private-skills'
        assert 'notes' in str(api({},skills_url))
        assert 'notes' not in str(traces()[-1]['context']['messages'][0]['sections']['skills'])
        import skill_learning
        verified = skill_learning.compare(skills,proposal_id,skills.version(proposal_id)['stamp'],infer=lambda *a,**k:GOOD)
        api(dict(action='approve',id=proposal_id,stamp=verified['stamp']),skills_url)
        fresh = answer(name,'检查技能版本')['context']['messages'][0]['sections']['skills']
        assert '<name>notes</name>' in fresh
        api(dict(action='disable',id=asset['id'],stamp=skills.version(asset['id'])['stamp']),skills_url)
        hidden = answer(name,'再次核对')['context']['messages'][0]['sections']
        assert 'experience-library' not in str(hidden) and 'SKILL_RESOURCE_348' in str(hidden)
        assert (seed/'SKILL.md').is_file()
        bot.message('/skills',thread=thread)
        wait(lambda: delivered('私人技能'), 'skills card')
        print('skill assets: read, script, search; native evidence, proposal, publication and disable live',flush=True)
        jobs.write_text(json.dumps([['skill_source',dict(name='fixture',edits=[
            dict(oldText='---\nfixture',newText='---\nshared change')])],
            ['skill_source',dict(name='demo-voice',edits=[dict(oldText='旧的测试流程',newText='新的测试流程')])]]))
        changed = answer(name,'请改这两份已有技能')['context']['messages']
        assert all(not x.get('isError') for x in changed[-3::2]), str(changed[-1])[:250]
        assert (voice/'SKILL.md').read_text().endswith('新的测试流程')
        assert (voice/'voice.py').read_text()=='untouched'
        assert (public/'fixture').is_symlink() and (skill/'SKILL.md').read_text().endswith('shared change')
        jobs.write_text(json.dumps([['skill_propose',dict(SPEC,name='demo-voice',description='语音测试：需按要求选取音色',body='确认音色后合成测试语音。',files=[],reason='候选测试')]]))
        result = answer(name,'另提一个语音技能改进建议')['context']['messages'][-1]
        assert '待审' in str(result),result
        assert (voice/'SKILL.md').read_text().endswith('新的测试流程')
        assert '公共' in api(dict(action='source',name='fixture'),skills_url)['text']
        bot.message('/skills demo-voice',thread=thread)
        wait(lambda: delivered('新的测试流程'), 'source preview')
        print('real Pi: edited native and public originals; separate proposal remains pending; TG and web agree',flush=True)
        pending = action(name, 'memory')['pending'][0]
        marker = 'UNIQUE-SHARED-RULE'
        edited = action(name, 'memory', action='edit', id=pending['id'], digest=pending['digest'], text=marker)
        assert edited['pending'][0]['id'] != pending['id']
        bot.message('/memory', thread=thread)
        wait(lambda: delivered(marker), 'new preview')
        approve = next(b['callback_data'] for b in bot.buttons(delivered(marker)[0]) if b['text'] == '批准')
        card_id = bot.next_id
        main_bot.press(approve, thread=thread, message_id=card_id)
        assert marker not in injected(answer(name, 'before approval'))
        assert len(delivered(marker)) == 1
        bot.press(approve, thread=thread, message_id=card_id)
        bot.press(approve, thread=thread, message_id=card_id)
        wait(lambda: len(brain.preview(row['dialog'])['active']) == 2, 'approved')
        assert marker in injected(answer(name, 'after approval', 'terminal'))
        assert len(action(name, 'memory')['recent']) == 1
        bot.message('/new 另一个私人话题', thread=thread)
        wait(lambda: len(assistant.state['topics']) == 2, 'TG private creation')
        other = next(t['session'] for t in assistant.state['topics'].values() if t['session'] != name)
        wait(lambda: assistant.web_binding(server.find_session(other)), 'new binding')
        assert assistant.web_topic(server.find_session(other))['title'] == 'AgentsBot · 另一个私人话题'
        assert model_status(other) == ('gpt-6.3-astra', 'low'), model_status(other)
        print('Telegram /new: Astra 6.3 Light', flush=True)
        for number in (1, 2):
            bot.message('/new', thread=thread)
            expected = f'助手{number}号'
            wait(lambda: len(assistant.state['topics']) == 2 + number, 'private /new')
            assert bot.sent('createForumTopic')[-1]['name'] == expected
            named = next(b for b in assistant.state['topics'].values() if b['title'] == expected)
            assert server.find_session(named['session'])['nickname'] == expected
        first = next(b for b in assistant.state['topics'].values() if b['title'] == '助手1号')
        action(first['session'], 'kill', confirm=first['session'])
        assert first['phase'] == 'closed'
        server.tmux('kill-session', '-t', '=' + named['session'])
        wait(lambda: named['phase'] == 'offline', 'number retained by offline topic')
        for number in (1, 3):
            previous = len(bot.sent('createForumTopic'))
            bot.message('/new', thread=thread)
            wait(lambda: len(bot.sent('createForumTopic')) > previous, 'next free private number')
            assert bot.sent('createForumTopic')[-1]['name'] == f'助手{number}号'
        assert named['phase'] == 'offline' and named['title'] == '助手2号'
        print('unnamed /new: 1, 2, close 1, offline 2, reuse 1 then 3; explicit topic retained', flush=True)
        time.sleep(.4)
        live_skill = next(a for a in skills.catalog(row['dialog']) if a['name']=='notes')
        clean_turn = answer(other,'session B clean')
        assert live_skill['path'] not in str(clean_turn) and '<name>notes</name>' not in str(clean_turn)
        assert marker not in injected(clean_turn)
        # Approving an explicit promotion is separate from publishing locally.
        global_note = api(dict(action='promote',id=proposal_id,stamp=skills.version(proposal_id)['stamp']),skills_url)
        shared = next(v for v in skills.list() if not v['owner'] and v['name']=='notes')
        verified = skill_learning.compare(skills,shared['id'],skills.version(shared['id'])['stamp'],infer=lambda *a,**k:GOOD)
        api(dict(action='approve',id=shared['id'],stamp=verified['stamp']),skills_url)
        live_skill = next(a for a in skills.catalog() if a['name']=='notes')
        jobs.write_text(json.dumps([['read',dict(path=live_skill['path'])]]))
        turn = answer(other, 'session B')
        assert '输入原文' in str(turn['context']['messages'][-1])
        assert live_skill['path'] in turn['context']['messages'][0]['sections']['skills']
        assert skills.events()[0]['ref'].startswith('pi:'+server.find_session(other)['dialog']+':')
        print('second real Pi read the newly approved version and logged its own evidence', flush=True)
        assert marker not in injected(turn) and 'Test module A' not in str(turn), 'new context only'
        assert not main_bot.sent('createForumTopic') and not main_bot.sent('sendDocument')
        for target in [name, other]:
            assert marker not in server.screen(target)
            assert marker not in Path(recovery.pi_identity(server, target)[0]).read_text()
        print('explicit TG approval; correct conversation; web and terminal refresh; new context; no transcript copy', flush=True)

        from private_skills import add, bundle
        from private_memory import digest
        first = None
        for total in (1,5,100):
            with brain.locked() as db, skills.transaction(True) as sql:
                for k in range({1:1,5:1,100:5}[total],total):
                    owner = '%024x'%k
                    p = brain.stage(db,owner,'fixture','USER','OTHER-DIALOG-'+str(k))
                    brain._decide(db,owner,'approve',p,digest(db['pending'][p]),None)
                    spec = dict(SPEC,description='OTHER-DIALOG-'+str(k),files={})
                    vid = add(sql,spec,skills.now(),None,'fixture',[],'released',owner)
                    bundle(skills.root/vid/spec['name'],spec,True)
                    sql.execute('update skills set current=?,enabled=1 where name=?',(vid,owner+':notes'))
                brain.save(db)
            sections = answer(name,'相同问题')['context']['messages'][0]['sections']
            merged = sections['agentsbot']+sections['skills']
            assert 'OTHER-DIALOG-' not in merged
            if first is None:
                first = merged
            assert merged==first
        print('1/5/100 dialogs: identical real request sections, bytes=',len(first.encode()),flush=True)
        jobs.write_text(json.dumps([['private_profile',dict(slot='current',instruction='切换本话题',effort='high')]]))
        switched_here = answer(name,'切换本话题到 High')
        wait(lambda:model_status(name)[1]=='high','current profile changed')
        assert model_status(other)[1]=='low'
        assert action(name,'memory',action='tasks')['profiles']['daily']=='gpt-6.3-astra:low'
        print('private model tool: current High, default and sibling Light',flush=True)
        options = action(name, 'model', op='open')['options']
        option = next(o for o in options if o['id'].startswith('openai-codex/gpt-') and not o['current'])
        action(name, 'model', op='select', id=option['id'])
        switched = answer(name, 'after switching model')
        assert marker in injected(switched) and option['id'].endswith('/' + switched['id'])
        print('switched', switched['id'], flush=True)
        jobs.write_text(json.dumps([['bash', {'command':'sleep 1; echo ready'}]]))
        count = len(delivered('FIXTURE-PASSED'))
        action(name, 'send', text='run sleep')
        wait(lambda: traces()[-1]['context']['messages'][-1]['role'] == 'toolResult', 'model request after tool')
        action(name, 'send', text='queued')
        wait(lambda: len(delivered('FIXTURE-PASSED')) == count + 2, 'two replies')
        assert all(marker in injected(t) for t in traces()[-3:])
        print('queued follow-up and tool continuation', flush=True)
        before = len(traces())
        original = Path(recovery.pi_identity(server, name)[0])
        wait(lambda: (bound.get('anchor') or {}).get('leaf') == recovery.pi_identity(server, name)[3], 'latest anchor')
        # Make manual compaction meaningful on this tiny isolated transcript.
        settings = home / '.pi/agent/settings.json'
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({'compaction': {'keepRecentTokens': 5}}))
        before_resume = model_status(name)
        assert before_resume[0] == switched['id']
        server.tmux('kill-session', '-t', '=' + name)
        wait(lambda: bound['phase'] == 'offline', 'topic offline')
        card = next(c for c in api()['recoveries'] if c['id'] == bound['rev'])
        assert 'resume' in card['actions'], card
        api(dict(id=card['id'], action='resume'), '/api/recovery')
        wait(lambda: bound['phase'] == 'active', 'restored')
        restored = bound['session']
        assert original == Path(recovery.pi_identity(server, restored)[0]) and before == len(traces())
        assert model_status(restored) == before_resume, (before_resume, model_status(restored))
        assert marker in injected(answer(restored, 'after restore'))
        assert len(delivered('FIXTURE-PASSED')) == count + 3
        print('exact recovery with no replay, same memory', flush=True)
        confirm = action(restored, 'native', command='compact')['confirm']
        action(restored, 'native', command='compact', confirm=confirm)
        assert sum(json.loads(line)['type'] == 'compaction' for line in original.read_text().splitlines()) == 1
        assert marker not in str(traces()[-1])
        assert marker in injected(answer(restored, 'after compaction'))
        assert marker not in original.read_text()
        data = action(restored, 'memory')
        undo = action(restored, 'memory', action='undo', id=data['recent'][0]['id'])['pending'][0]
        action(restored, 'memory', action='approve', id=undo['id'], digest=undo['digest'])
        assert marker not in injected(answer(restored, 'new preference no longer present'))
        print('compaction excludes injected preference; approved reversal effective in other session', flush=True)

        labels = [f'BATCH-PREFERENCE-{i}' for i in range(5)]
        jobs.write_text(json.dumps([['memory_propose', {'scope': 'USER', 'text': label, 'share':True}] for label in labels]))
        answer(restored, 'remember these five preferences')
        wait(lambda: delivered(labels[-1]), 'batch proposal')
        offer = delivered(labels[-1])[0]
        assert all(delivered(label) == [offer] for label in labels)
        card_id = bot.next_id
        approve = next(b['callback_data'] for b in bot.buttons(offer) if b['text'] == '全部批准')
        bot.press(approve, thread=thread, message_id=card_id)
        wait(lambda: any(m['message_id'] == card_id and '已保存 5 条' in m['text']
                         for m in bot.sent('editMessageText')), 'edited in place')
        assert not action(restored, 'memory')['pending']
        context = injected(answer(other, 'batch in another session'))
        assert all(label in context and delivered(label) == [offer] for label in labels)
        print('five proposals, one card, one click, in-place result, active in another session', flush=True)

        # All of these are new, format-aware hosts. Cut over only the disposable brain.
        import private_state, private_global, private_inbox
        plan = private_state.migrate(brain)
        assert not plan['old_hosts'], plan
        private_state.migrate(brain,plan['digest'])
        global_data = api({},'/api/private-review')
        assert global_data['plan']['count'] and not global_data['plan']['policy']['enabled']
        proposal = 'GLOBAL-REVIEW-PROOF'
        def once(rows, model):
            return [dict(source=next(r['id'] for r in rows if r['role']=='user'),
                         scope='MEMORY', text=proposal)]
        private_global.run(brain, global_data['plan']['digest'], history=assistant.history, infer=once)
        private_inbox.deliver(assistant)
        wait(lambda: delivered(proposal), 'one offline inbox card')
        assert len(delivered(proposal))==1
        review_card = delivered(proposal)[0]
        assert not review_card.get('message_thread_id')
        message_id = bot.next_id
        approve_global = next(b['callback_data'] for b in bot.buttons(review_card) if b['text']=='批准')
        bot.press(approve_global, message_id=message_id)
        wait(lambda: not brain.preview(private_global.GLOBAL)['pending'], 'global approval without bound session')
        assert proposal in injected(answer(other,'cross-topic ledger approval'))
        assert marker not in brain.select(row['dialog'],'')
        print('live compatible cutover, offline review, one global card and next Pi request verified', flush=True)
        jobs.write_text(json.dumps([['private_task',dict(op='create',instruction='后台做验收',goal='JOB-DEMO-accept',mode='agent')]]))
        answer(restored,'后台做验收')
        wait(lambda:delivered('JOB-ACCEPTED-389'),'background reply',20)
        assert delivered('JOB-ACCEPTED-389')[0]['message_thread_id']==thread
        data = action(restored,'memory',action='tasks')
        assert data['jobs'][0]['calls']==1 and data['jobs'][0]['usage']==120
        assert not action(other,'memory',action='tasks')['jobs']
        bot.message('/tasks',thread=thread)
        wait(lambda:delivered('后台与模型 · 本话题'),'tasks card')
        assert len(delivered('JOB-ACCEPTED-389'))==1
        print('private Pi tool -> ledger -> SDK -> original Telegram topic and web, 1 delivery',flush=True)
        from task_runtime import Tasks
        queue = Tasks(brain)
        for token in ('X','Y'):
            queue.add(row['dialog'],'parallel-'+token,dict(goal='JOB-PARALLEL-'+token))
        wait(lambda:all((home/('working-'+k)).exists() for k in 'XY'),'two SDK workers',20)
        action(restored,'send',text='前台继续聊天')
        wait(lambda: '前台继续聊天' in str(traces()[-1]),'foreground during parallel jobs')
        assert all(x['phase']=='running' for x in queue.list(row['dialog'])[:2])
        (home/'unblock-jobs').touch()
        wait(lambda:all(len(delivered('DONE-PARALLEL-'+k))==1 for k in 'XY'),'two replies',20)
        print('two real SDK workers overlap, foreground continues, each receipt once',flush=True)

        data = action(restored,'memory',action='tasks')
        assert data['idle'] and not data['override'] and data['learning']['gapMinutes']==120
        before = len(traces())
        turn = answer(restored,'LEARN-NATIVE-635')
        assert '<!--ab:learn-->' in injected(turn)
        assert len(traces())==before+1 and not delivered('<!--ab:learn-->')
        assert '<!--ab:learn-->' not in original.read_text() and 'agentsbotLearn' in original.read_text()
        from private_learning import material
        flags = {}
        words = material(brain,row['dialog'],signals=flags)
        assert any('LEARN-NATIVE-635' in r['text'] and flags.get(r['revision'])=='hint' for r in words)
        jobs.write_text(json.dumps([['private_task',dict(op='learning',instruction='进化间隔改成 6 小时',gapMinutes=360)]]))
        next_turn = answer(restored,'进化间隔改成 6 小时')
        assert 'agentsbotLearn' not in str(next_turn['context']['messages'][1:])
        assert '<!--ab:learn-->' not in str(next_turn['context']['messages'][1:])
        assert action(other,'memory',action='tasks')['learning']['gapMinutes']==360
        print('real Pi: one hint, no extra request, clean final and history, shared timing by instruction',flush=True)
        for k in range(4):
            answer(restored,'progress '+str(k))
        def compactions():
            return sum(json.loads(line)['type']=='compaction' for line in original.read_text().splitlines())
        count_before_idle = compactions()
        (home/'long-idle').touch()
        answer(restored,'a decision before leaving')
        wait(lambda:compactions()==count_before_idle+1,'idle extension compaction',14)
        data = action(restored,'memory',action='tasks',op='idle',enabled=False)
        assert not data['idle']
        assert '<!--ab:learn-->' not in injected(answer(restored,'plain after opt out'))
        print('idle on -> long private context -> native compaction exactly once -> idle off',flush=True)
        path = server.save_upload(b'SAFE-FILE-7790', None, 'report.txt')
        staged = answer(restored, 'read this file\n文件：' + path)
        new_file = next(work.glob('*report.txt'))
        assert new_file.read_bytes() == b'SAFE-FILE-7790' and path not in str(staged)
        (home / 'send').write_text(str(new_file))
        action(restored, 'send', text='file return')
        wait(lambda: delivered('回传这个项目文件'), 'file offer')
        key = next(b['callback_data'] for b in bot.buttons(delivered('回传这个项目文件')[-1]) if b['text']=='确认回传')
        assert not bot.sent('sendDocument')
        bot.press(key, thread=thread)
        bot.press(key, thread=thread)
        wait(lambda: bot.sent('sendDocument'), 'send approved file')
        assert len(bot.sent('sendDocument')) == 1 and not main_bot.sent('sendDocument')
        print('staged and confirmed file transfer, duplicate click ignored')
        (home / 'send').write_text(str(external / 'report.txt'))
        action(restored, 'send', text='return native artifact')
        wait(lambda: delivered(str(external / 'report.txt')), 'native file offer')
        key = next(b['callback_data'] for b in bot.buttons(delivered(str(external / 'report.txt'))[-1])
                   if b['text'] == '确认回传')
        assert len(bot.sent('sendDocument')) == 1
        bot.press(key, thread=thread)
        wait(lambda: len(bot.sent('sendDocument')) == 2, 'confirmed native file')
        print('external project artifact returned by explicit confirmation')

        # Pi detaches a command's process group. An Esc receipt or an idle prompt
        # alone doesn't show that the shell's descendants stopped.
        jobs.write_text(json.dumps([['bash', {'command':
            'sleep 25 & echo $! > worker.pid; wait; touch finished'}]]))
        count = len(delivered('FIXTURE-PASSED'))
        bot.message('cancel slow command', thread=thread)
        worker = work / 'worker.pid'
        wait(lambda: worker.exists() and worker.read_text().strip(), 'running child')
        pid = int(worker.read_text())
        os.kill(pid, 0)
        bot.message('/cancel', thread=thread)
        wait(lambda: recovery.pi_identity(server, restored)[4] == 'idle', 'cancel shell', 8)

        def stopped():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False

        wait(stopped, 'cancel descendant', 3)
        assert not (work / 'finished').exists()
        assert len(delivered('FIXTURE-PASSED')) == count
        answer(restored, 'continue after cancel', 'terminal')
        assert len(delivered('FIXTURE-PASSED')) == count + 1
        print('cancel stopped shell and descendant, resumed in terminal')
        assert not business.state['topics'] and marker not in json.dumps(main_bot.calls)
        normal = api(dict(agent='pi', nickname='work-check'))['name']
        wait(lambda: business.web_binding(server.find_session(normal)), 'work binding')
        wait(lambda: server.tmux('display-message','-p','-t',server.target(normal),
             '#{@agent-chat-pi-busy}').strip() == 'idle', 'work idle')
        assert model_status(normal) == ('gpt-6.3-astra','xhigh'), model_status(normal)
        print('work Pi: Astra 6.3 Extra High', flush=True)
        earlier = len(traces())
        action(normal,'send',text='ordinary work session')
        wait(lambda: len(traces()) > earlier, 'work model request')
        wire = json.dumps(traces()[-1])
        for token in ('history_search','history_read','private_search','memory_propose','skill_propose','skill_source','private_task','private_profile','<name>notes</name>','agentsbot',proposal):
            assert token not in wire, token
        print('work Pi has no personal history tools, memory or injected sections',flush=True)

        normal_topic = business.web_topic(server.find_session(normal))
        wait(lambda: normal_topic.get('last_reply'), 'first work answer')
        for target,t in ((restored,bound),(normal,normal_topic)):
            before = len(traces())
            old_reply = t.get('last_reply')
            alerts.clear()
            reset[0] = 0
            (home/'reject-quota').touch()
            action(target,'send',text='check quota timer')
            wait(lambda:t.get('quota') and t['quota'].get('reset'),'quota timer',22)
            wait(lambda:len(alerts)==2 and t.get('last_reply')!=old_reply,'resumed after verified reset',28)
            assert '北京' in alerts[0][2] and '提交继续指令' in alerts[1][2],alerts
            assert ('助手' in alerts[1][0])==(target==restored)
            assert len(traces())==before+2 and recovery.CONTINUE in str(traces()[-1]['context']['messages'][-1])
            assert not t.get('quota') and not t.get('interrupted')
        print('real private and work Pi: quota timer, two isolated notices each, one continuation each',flush=True)
        (home / 'fill-context').touch()
        action(normal,'send',text='A synthetic decision to confirm during compaction. ' * 4)
        wait(lambda: (home/'compressing').exists(), 'automatic compaction')
        def confirmations():
            return [m for m in main_bot.sent('sendMessage') if 'CONFIRM-BEFORE-COMPACTION' in m['text']]
        wait(lambda: confirmations() and not normal_topic.get('progress'), 'deliver during compaction', 5)
        assert 'Auto-compacting' in server.screen(normal)
        assert next(r for r in api()['sessions'] if r['name']==normal)['state']=='idle'
        # An idle private Pi must upgrade while work is compacting. Both bots share one command.
        other_topic = assistant.web_topic(server.find_session(other))
        active = (normal_topic,bound,other_topic)
        snapshots = [t.copy() for t in active]
        empty = [t for t in assistant.state['topics'].values() if t['phase']=='active' and not t.get('anchor')]
        unchanged = {t['run'] for t in empty}
        assert len(unchanged)==2
        server.tmux('send-keys','-t',server.target(other),'-l','HOLD-DRAFT')
        wait(lambda: server.pi_editor_text(server.screen(other))=='HOLD-DRAFT','draft visible')
        # Install an actual extension after all five processes started.
        (agent/'extensions/upgraded.ts').write_text(
            "import {appendFileSync} from 'node:fs'; export default function(pi) {"
            "pi.on('session_start',(_,ctx)=>{appendFileSync(process.env.HOME+'/upgraded',"
            "ctx.sessionManager.getSessionId()+'\\n')}); }")
        assert all('restart' in {c['command'] for c in x.sent('setMyCommands')[-1]['commands']} for x in bots)
        before = len(traces())
        bot.message('/restart',thread=thread)
        wait(lambda: delivered('全局升级'), 'global upgrade card',5)
        main_bot.message('/restart')
        wait(lambda: bound['phase']=='active' and bound['run']!=snapshots[1]['run'],'idle private Pi restarted',25)
        assert normal_topic['run']==snapshots[0]['run'] and 'Auto-compacting' in server.screen(normal)
        assert len(traces())==before
        assert other_topic['run']==snapshots[2]['run'] and server.pi_editor_text(server.screen(other))=='HOLD-DRAFT'
        server.tmux('send-keys','-t',server.target(other),*(['BSpace']*len('HOLD-DRAFT')))
        (home/'hold-compaction').unlink()
        wait(lambda: 'Auto-compacting' not in server.screen(normal), 'compression done')
        time.sleep(.8)
        assert len(confirmations()) == 1 and not normal_topic.get('progress')
        # Pi summarizes the history, then the prefix of this split turn. Verify that second
        # model request belongs to compaction before work restarts, not to a replay.
        prefix, = traces()[before:]
        last = prefix['context']['messages'][-1]['content'][0]['text']
        assert 'A synthetic decision to confirm during compaction' in last
        assert 'Only summarize information explicitly present above.' in last
        assert normal_topic['run']==snapshots[0]['run']
        after_compaction = len(traces())
        print('real Pi: exactly one work answer, no progress while auto-compacting',flush=True)
        def reports(fake):
            return [m for m in fake.sent('editMessageText') if '全局升级结束' in m['text']]
        wait(lambda: reports(bot),'one final card',35)
        assert '成功 3 · 等待 0 · 跳过 2 · 失败 0' in reports(bot)[0]['text'], reports(bot)
        assert {t['run'] for t in empty}==unchanged and named['phase']=='offline'
        assert sorted((home/'upgraded').read_text().splitlines())==sorted(t['anchor']['id'] for t in snapshots)
        for old,t in zip(snapshots,active):
            assert old['run']!=t['run'] and t['phase']=='active'
            assert old['last_reply']==t['last_reply']
            assert all(t['anchor'].get(k)==old['anchor'].get(k) for k in ('id','dialog','cwd','model','model_provider','effort'))
        assert len(traces())==after_compaction and len(confirmations())==1
        assert len(delivered('全局升级'))==len(reports(bot))==1 and not reports(main_bot)
        print('dual Bot global upgrade: new extension in 3 real Pi, 2 empty skipped, draft and compaction deferred, one summary, no replay',flush=True)

        # Cold pane loss: send immediately, even before the second failed poll.
        wait(lambda: bound.get('anchor') and bound['phase']=='active', 'current personal binding')
        previous = bound['anchor']['id']
        last = bound['session']
        before = len(traces())
        assert recovery.validate(home,'pi',bound['anchor']) and not bound.get('unverified')
        server.tmux('kill-session','-t','='+last)
        bot.message('AFTER-COLD-START',thread=thread)
        wait(lambda: len(traces())>before,'automatic first message after loss')
        wait(lambda: bound['phase']=='active' and bound['session']!=last,'replacement pane')
        current = bound['session']
        wait(lambda: recovery.pi_identity(server,current)[4]=='idle' and bound['anchor']['state']=='done','auto idle')
        assert previous == bound['anchor']['id'] and 'AFTER-COLD-START' in str(traces()[-1])
        assert len(traces())==before+1
        def press_label(label, which=None):
            def lookup():
                return next((button['callback_data'] for m in reversed(bot.sent('sendMessage',which))
                             for button in bot.buttons(m) if label in button['text']),None)
            wait(lookup,label)
            bot.press(lookup(),thread=which)
        wait(lambda: bound['anchor']['leaf']==recovery.pi_identity(server,current)[3], 'latest cold leaf')
        bot.message('/close',thread=thread)
        press_label('确认关闭',thread)
        wait(lambda: bound.get('closed'),'archive')
        entries = api(path='/api/archives')['items']
        closed = next(c for c in entries if c['title']==bound['title'])
        assert closed['private'] and previous not in json.dumps(entries)
        bot.message('/sessions 开发验收')
        press_label('重新打开')
        wait(lambda: any(not t.get('closed') and t.get('phase')=='active'
             and (t.get('anchor') or {}).get('id')==previous for t in assistant.state['topics'].values()),'reopened')
        reopened = next(t for t in assistant.state['topics'].values() if not t.get('closed')
                        and (t.get('anchor') or {}).get('id')==previous)
        target = assistant.thread_for(reopened)
        assert target!=thread and len(traces())==before+1
        assert closed not in api(path='/api/archives')['items']
        assert Path(recovery.pi_identity(server,reopened['session'])[0])==original
        bot.message('CHECK-REOPEN',thread=target)
        wait(lambda: len(traces())==before+2 and 'CHECK-REOPEN' in str(traces()[-1]),'chat in rebuilt topic')
        assert 'AFTER-COLD-START' in str(traces()[-1])
        print('same private history: cold auto message once, TG close, web archive, TG search/reopen without replay',flush=True)

        # With an actual ancestor skill Pi must make its normal trust decision. A timeout must
        # neither approve the folder nor leave an invisible session holding the same history.
        sample = shared_skills / 'local'
        sample.mkdir()
        (sample/'SKILL.md').write_text('---\nname: local\ndescription: local test\n---\nlocal')
        def panes():
            return set(server.tmux('list-panes','-a','-F','#{session_name}').splitlines())
        before_panes = panes()
        before_meta = set(server.load('sessions.json', {}))
        before_calls = len(traces())
        server.PRIVATE_TRUST_SECONDS = 1.5
        bot.message('/new 有目录资源')
        wait(lambda: delivered('需要确认项目资源'), 'native trust prompt notice', 12)
        wait(lambda: delivered('项目确认超时'), 'native trust timeout', 12)
        assert before_panes == panes() and before_meta == set(server.load('sessions.json', {}))
        assert not (agent/'trust.json').exists() and before_calls == len(traces())
        server.PRIVATE_TRUST_SECONDS = 20
        bot.message('/new 手动确认')
        wait(lambda: len(delivered('需要确认项目资源')) == 2, 'second native prompt')
        pending, = panes()-before_panes
        assert pending in delivered('需要确认项目资源')[-1]['text']
        assert 'Trust project folder?' in server.screen(pending)
        bot.message('/new 手动确认')
        wait(lambda: delivered('正在等待项目确认'), 'duplicate /new refused before queuing', 5)
        assert panes()-before_panes == {pending}
        assert not any(t['session']==pending for t in assistant.state['topics'].values())
        server.send_keys(pending, 'Escape')  # operator declines; no persistent authorization
        wait(lambda: any(t['session']==pending for t in assistant.state['topics'].values()), 'manual trust continuation')
        assert not (agent/'trust.json').exists() and before_calls == len(traces())
        print('real skill prompt, verified timeout cleanup, manual decline and retry confirmed',flush=True)
    except Exception:
        if 'bound' in locals():
            print('binding',bound.get('phase'),bound.get('unverified'), bool(recovery.validate(home,'pi',bound.get('anchor'))))
        print('model sequence', [[m['role'] for m in turn['context']['messages'][-4:]] for turn in traces()[-4:]] if (home / 'trace').exists() else [])
        print('last TG notices', [p.get('text','')[:80] for p in bot.sent('sendMessage')[-4:]])
        print(server.tmux('list-panes', '-a', '-F', '#{session_name} #{AC_PRIVATE} #{pane_pid} #{pane_dead} #{@agent-chat-pi-id}'))
        for key in server.tmux('list-sessions', '-F', '#{session_name}').strip().splitlines():
            if key.startswith('assistant-'):
                print(server.screen(key)[-1200:])
        raise
    finally:
        for b in bridges:
            b.stopped.set()
        web.shutdown()
        for fake in bots:
            fake.close()
        server.tmux('kill-server', check=False)
        time.sleep(.7)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='ab-smoke.', dir='/private/tmp') as tmp:
        main(Path(tmp))
