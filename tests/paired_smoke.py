"""Run just the paired acceptance path. Real SDK terminal and worker, disposable stores, no external network."""
from pathlib import Path
import os
import subprocess
import json
import shutil
import sys
import tempfile
import time

import private_smoke
from recovery_smoke import wait


def patch_once(path,anchor,text):
    old = path.read_text()
    assert old.count(anchor)==1,anchor
    path.write_text(old.replace(anchor,text))


def prepare(app,brain,bridge):
    import private_accounts as pa
    assert app.parent/'home'==Path.home() and not (Path.home()/'.pi/agent/auth.json').exists()
    deny = app/'offline.cjs'
    deny.write_text("""const {Socket}=require('node:net'),orig=Socket.prototype.connect;
Socket.prototype.connect=function(...args) {
  const a=Array.isArray(args[0])?args[0][0]:args[0];
  if (typeof a?.path==='string' || typeof a==='string' && a.startsWith('/')) return orig.apply(this,args);
  throw new Error('fixture: external network disabled');
};""")
    os.environ['NODE_OPTIONS']='--require='+str(deny)
    shutil.copyfile(Path(__file__).with_name('paired_provider.mjs'),app/'paired_provider.mjs')
    runtime=app/'account_runtime.mjs'
    patch_once(runtime,'AuthStorage.create()', "AuthStorage.inMemory({[providerId]:personal()})")
    if sys.argv[1:]!=['transport']:
        patch_once(runtime,'const base=openaiCodexProvider();',
            "const base=transport(openaiCodexProvider(),await load(root,ai+'index.js'));")
    patch_once(runtime,'const providerId=',"import {personal,transport} from './paired_provider.mjs';\nconst providerId=")
    patch_once(app/'account_login.py','    api = c.CDLL(\'/System/Library/Frameworks/Security.framework/Security\')',
        """    assert generation==1
    flag = Path.home()/'refreshed'
    if (Path.home()/'locked').exists():
        raise OSError('locked')
    if value:
        flag.write_text(str(value['expires']))
    claims={'https://api.openai.com/auth':dict(chatgpt_account_id='workspaceB',chatgpt_user_id='userB')}
    return dict(type='oauth',refresh='fixture',access='.'+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()+'.',
                accountId='workspaceB',expires=int(flag.read_text()) if flag.exists() else 0)""")
    bindings={s:pa.Binding(s,1,pa.fingerprint('user'+s),pa.fingerprint('workspace'+s),'codex') for s in 'AB'}
    pa.publish(brain,bindings,0)
    if sys.argv[1:] in (['native'],['web-job']):
        (Path.home()/'.pi/agent/settings.json').write_text(json.dumps({'compaction':{'keepRecentTokens':5}}))
    deadline = [None]
    def check(memory,binding,spec,now):
        assert spec=='gpt-6.3-astra:low',spec
        if not deadline[0]:
            deadline[0]=now+14
        if binding.slot==('B' if (Path.home()/'reverse').exists() else 'A'):
            return pa.Report(binding,now,'exhausted',(dict(minutes=300,used=100,reset_at=now+3600),),now+3600)
        if sys.argv[1:]==['delayed'] and now<deadline[0]:
            return pa.Report(binding,now,'exhausted',(dict(minutes=300,used=100,reset_at=deadline[0]),),deadline[0])
        return pa.Report(binding,now,'available',(dict(minutes=300,used=1,reset_at=now+500),))
    pa.check=check
    bridge.agy_web_url=lambda port:'https://example.test/'


def verify(home,brain,server,assistant,bound,thread,bot,api,traces,alerts):
    import recovery
    import private_accounts as pa
    name=bound['session']
    row=server.find_session(name)
    assert row['account']=='A:1'
    def action(endpoint,**params):
        return api(dict(run=row['run'],binding=bound['rev'],**params),'/api/sessions/'+name+'/'+endpoint)
    native=sys.argv[1:] in (['native'],['web-job'])
    if native:
        for i in range(3):
            last=bound.get('last_reply')
            action('send',text='long fixture %d '%i+'early '*2600)
            wait(lambda:bound.get('last_reply')!=last and recovery.pi_identity(server,name)[4]=='idle','history',23)
        history=Path(recovery.pi_identity(server,name)[0])
        confirm=action('native',command='compact')['confirm']
        action('native',command='compact',confirm=confirm)
        assert sum(json.loads(line)['type']=='compaction' for line in history.read_text().splitlines())==1
        (Path(row['project'])/'seed').write_text('NATIVE-READ-928')
        (home/'job').write_text(json.dumps([['memory_read',{}],['read',dict(path='seed')],
            ['bash',dict(command='echo SHELL-012')],['mcp__proof__sample',{}]]))
    first=bound.get('last_reply')
    action('send',text='ORIGINAL-STEP')
    wait(lambda: bound.get('last_reply')!=first,'first answer',22)
    if native:
        assert all(k in str(traces()[-1]) for k in ('NATIVE-READ-928','SHELL-012','MCP_SAMPLE_91','私人助手背景','SOUL'))
        wait(lambda:recovery.pi_identity(server,name)[4]=='idle','settled')
        print('paired native: compacted history, private memory, read, bash and MCP',flush=True)
    calls=len(traces())+1
    original=bound['anchor']['id']
    before=bound['last_reply']
    (home/'reject-quota').touch()
    action('send',text='NO-REPLAY-QUOTA')
    wait(lambda:(bound.get('quota') or {}).get('offer'),'paired offer',26)
    assert bound['anchor']['quota_account']=='A:1'
    status=action('memory',action='accounts',op='view')
    delayed = sys.argv[1:]==['delayed']
    label='切到 B，恢复后继续' if delayed else '切到 B，立即继续'
    assert status['paired'] and label in status['card']['actions'].values()
    assert (home/'proof').read_text().splitlines()==['A']*calls
    def button():
        return next((btn for msg in reversed(bot.sent()) for btn in bot.buttons(msg)
                    if btn['text']==label),None)
    wait(button,'Telegram recommendation')
    assistant.buttons.clear()
    if sys.argv[1:]==['web-job']:
        bot.message('/usage',thread=thread)
        wait(lambda:any('当前执行账号 A' in m.get('text','') and 'B · 可用' in m.get('text','')
                        for m in bot.sent('editMessageText')),'read-only paired Telegram usage')
        assert len(traces())==calls and bound['quota']['target']=='A:1'
        print('paired /usage: A and B without execution',flush=True)
    if sys.argv[1:]==['disconnected']:
        assert str(os.environ['AGENT_CHAT_TMUX'])==str(home.parent/'isolated-tmux')
        server.tmux('kill-session','-t','='+name)
        wait(lambda:bound['phase']=='offline','disconnected')
        card,=api(None,'/api/private-quota')['items']
        assert card['waiting']=='A' and len(traces())==calls
        result=api(dict(id=card['id'],action=next(k for k,v in card['actions'].items() if v==label)),'/api/recovery')
        assert result['card']['waiting']=='B'
        print('paired disconnected: read-only mail landing, choice after original terminal exited',flush=True)
    elif delayed:
        card=status['card']
        result=api(dict(id=card['id'],action=next(k for k,v in card['actions'].items() if v==label)),'/api/recovery')
        assert result['card']['waiting']=='B' and result['card']['reset']<card['reset']
        assert '已选 B' in result['card']['note'] and bound['session']==name
        assert server.find_session(name)['account']=='A:1' and len(traces())==2
        print('paired web: selected B, countdown saved, no new model call or early pane replacement',flush=True)
    else:
        bot.press(button()['callback_data'],thread=thread)
    wait(lambda:(bound.get('quota') or {}).get('target')=='B:1' or bound.get('consumed'),'choice',15)
    wait(lambda:bound.get('last_reply')!=before and not bound.get('quota') and
         (bound.get('anchor') or {}).get('state')=='done','resumed reply',38)
    assert bound['anchor']['id']==original and bound['session']!=name
    assert server.find_session(bound['session'])['account']=='B:1'
    assert pa.preference(brain,row['dialog'])=='B:1'
    assert (home/'proof').read_text().splitlines()==['A']*calls+['B']
    requests=traces()
    assert len(requests)==calls+1 and 'ORIGINAL-STEP' in str(requests[-1])
    assert recovery.CONTINUE in str(requests[-1]['context']['messages'][-1])
    assert len(alerts)==2 and ('可少等' if delayed else '现在可用') in alerts[0][2] and '已提交' in alerts[1][2],alerts
    assert not (home/'.pi/agent/auth.json').exists()
    assert (home/'refresh-count').read_text().splitlines()==['B']
    print('paired: A refusal; usage read-only; one B continuation; native history and model intact',flush=True)
    if native:
        for k in ('MCP_SAMPLE_91','SHELL-012','codemode','memory_read','SKILL_RESOURCE_348','NATIVE_USER_RULE_26'):
            assert k in str(requests[-1]),k
        target=bound['session']
        assert Path(recovery.pi_identity(server,target)[0])==history
        assert server.tmux('display-message','-p','-t',server.target(target),'#{alternate_on}').strip()=='0'
        (home/'reverse').touch()
        (home/'reject-quota').touch()
        from task_runtime import Tasks
        q=Tasks(brain)
        pid=q.add(row['dialog'],'synthetic',dict(goal='JOB-DEMO-accept',mode='agent'))
        def recommendation():
            return next((btn for msg in reversed(bot.sent()) for btn in bot.buttons(msg)
                        if btn['text']=='切到 A，立即继续'),None)
        wait(recommendation,'worker suggestion',26)
        with brain.locked() as db:
            run=db.sql.execute('select id,account,phase from task_runs where plan=?',(pid,)).fetchone()
            assert tuple(run)[1:]==('B:1','quota')
        assistant.buttons.clear()
        if sys.argv[1:]==['web-job']:
            job,=api(None,'/api/private-quota')['items']
            assert job['waiting']=='B' and job['id'].startswith('job:') and 'cancel_timer' in job['actions']
            result=api(dict(id=job['id'],action=next(k for k in job['actions'] if k.startswith('switch:'))),'/api/recovery')
            assert result['card']['waiting']=='A' and not result['card']['actions']
            print('paired mail landing: job only, original occurrence, authenticated POST',flush=True)
        else:
            bot.press(recommendation()['callback_data'],thread=thread)
        def completed():
            with brain.locked() as db:
                return db.sql.execute("select count(*) from task_runs where plan=? and id=? and phase='done' "
                    "and account='A:1' and selection is not null and delivery='sent'",(pid,run[0])).fetchone()[0]
        wait(completed,'worker receipt',28)
        assert pa.preference(brain,row['dialog'])=='B:1'
        assert (home/'proof').read_text().splitlines()==['A']*calls+['B','B','A']
        assert server.find_session(target)['account']=='B:1'
        print('paired worker: B refusal, A only for same occurrence, receipt sent, foreground stayed B',flush=True)


def transport(home,app):
    # Exercise the original provider right down to request headers without allowing a socket.
    from private_profiles import node_command
    node,_,root=node_command()
    (home/'refreshed').write_text('4102444800000')
    code="""
        import {runtimeFor} from './account_runtime.mjs';
        import assert from 'node:assert/strict';
        import * as zlib from 'node:zlib';
        const identities=[],keys=[];
        globalThis.fetch=async function(url,options) {
            const headers=new Headers(options.headers);
            identities.push(headers.get('chatgpt-account-id'));
            const body=JSON.parse(headers.get('content-encoding')==='zstd'?zlib.zstdDecompressSync(options.body):options.body);
            if (body.previous_response_id || !body.input.length) throw Error('invalid context');
            keys.push(body.prompt_cache_key);
            return new Response('offline boundary',{status:400});
        };
        for (const slot of ['A','B']) {
            const runtime=await runtimeFor(process.argv[1],slot+':1',process.argv[2]);
            const model=runtime.getModel('openai-codex','gpt-6.3-astra');
            const stream=runtime.streamSimple(model,{messages:[{role:'user',content:'fixture',timestamp:1}]},
                {sessionId:'same-local-history',reasoning:'low',maxRetries:0,transport:'sse'});
            const result=await stream.result();
            assert.equal(result.stopReason,'error');
        }
        assert.deepEqual(identities,['workspaceA','workspaceB']);
        assert.ok(keys[0] && keys[1] && keys[0]!==keys[1]);
    """
    proc=subprocess.run([node,'--input-type=module','-e',code,root,sys.executable],cwd=app,
                        text=True,capture_output=True,timeout=25)
    if proc.returncode:
        raise AssertionError('offline transport failed: '+','.join(
            line.strip()[:80] for line in proc.stderr.splitlines() if line.strip().startswith('at file:')))
    print('paired transport: native Codex request headers matched A and B; distinct cache keys, zero external calls')


def workers(home,brain):
    import private_accounts as pa
    from private_profiles import node_command
    cmd=[*node_command(),'B:1',sys.executable]
    request=json.dumps(dict(id='gpt-6.3-astra',reasoning='low',context=dict(messages=[
        dict(role='user',content='offline',timestamp=1)])))
    def launch():
        return subprocess.Popen(cmd,text=True,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    def finish(proc,ok):
        out,_=proc.communicate(request,timeout=30)
        assert (proc.returncode==0)==ok and ('FIXTURE-PASSED' in out)==ok
    children=[launch() for _ in range(3)]
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda child:finish(child,True),children))
    assert (home/'refresh-count').read_text().splitlines()==['B']
    (home/'locked').touch()
    finish(launch(),False)
    (home/'locked').unlink()
    pa.revoke(brain,1)
    finish(launch(),False)
    assert (home/'proof').read_text().splitlines()==['B']*3
    print('paired workers: 3 processes, 1 serialized refresh, lock and revocation stop without fallback',flush=True)


if __name__=='__main__':
    with tempfile.TemporaryDirectory(prefix='ab-paired.',dir='/private/tmp') as tmp:
        if sys.argv[1:] in (['workers'],['transport']):
            home=Path(tmp)/'home'
            app=Path(tmp)/'app'
            home.mkdir()
            app.mkdir()
            for pattern in ('*.py','*.mjs'):
                for path in private_smoke.SOURCE.glob(pattern):
                    shutil.copyfile(path,app/path.name)
            path=os.environ['PATH']
            os.environ.clear()
            os.environ['PATH']=path
            os.environ.update(HOME=str(home),PI_CODING_AGENT_DIR=str(home/'.pi/agent'),PI_OFFLINE='1',
                              TEST_PYTHON=sys.executable,TEST_PROVIDER=str(Path(__file__).with_name('private_fixture.py').resolve()))
            sys.path.insert(0,str(app))
            from private_memory import Memory
            import telegram_bridge
            (home/'.agentsbot').mkdir()
            brain=Memory(home/'.agentsbot/brain')
            brain.initialize(transactional=True)
            prepare(app,brain,telegram_bridge)
            if sys.argv[1:]==['transport']:
                transport(home,app)
            else:
                workers(home,brain)
        else:
            private_smoke.main(Path(tmp),paired=sys.modules[__name__])
