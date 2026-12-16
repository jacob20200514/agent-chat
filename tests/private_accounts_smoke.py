"""Check the installed Pi CLI and SDK credential boundary in a fresh offline HOME."""
from collections import Counter
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from recovery_smoke import wait


def run(home):
    pi = Path(shutil.which('pi')).resolve()
    agent = home/'.pi/agent'
    agent.mkdir(parents=True)
    (home/'DISPOSABLE').touch()
    project = home/'project'
    project.mkdir()
    fixture = Path(__file__).with_name('account_provider.mjs').resolve()
    deny = home/'offline.cjs'
    deny.write_text("require('node:net').Socket.prototype.connect = () => {throw new Error('offline')};")
    env = dict(HOME=str(home), PATH=os.environ['PATH'], PI_OFFLINE='1', PI_CODING_AGENT_DIR=str(agent),
               PROBE_PI=str(pi.parents[2]), NODE_OPTIONS='--require='+str(deny), ZDOTDIR=str(home),
               LANG='en_US.UTF-8', TERM='xterm-256color')
    # Synthetic provenance only: even in the disposable home there is no bearer or refresh secret.
    auth = agent/'auth.json'
    original = json.dumps({'openai-codex':dict(type='oauth', access='', refresh='', expires=4102444800000, fixture='A')})
    auth.write_text(original)
    events = home/'events'
    events.touch()
    subprocess.run(['node','--input-type=module','-e',
                    'const test=await import(process.argv[1]); await test.probeSdk()',fixture.as_uri()],
                   cwd=project,env=env,check=True,timeout=25)
    assert Counter(events.read_text().splitlines()) == {'refresh:A':1,'refresh:B':1,'sent:A':2,'sent:B':2}
    assert auth.read_text() == original
    print('SDK: A/B isolated, 4 local replies, 2 refreshes, no fallback after revocation',flush=True)
    cli = [str(pi),'--tui-mode','regular','--provider','openai-codex','--model','gpt-6.3-astra',
           '--thinking','low','-e',str(fixture)]
    # One native CLI extension registration, same provider name; observe the selected local identity.
    def tmux(*args, check=True):
        return subprocess.run(['tmux','-S',str(home/'mux'),'-f','/dev/null',*args],cwd=project,env=env,
                              capture_output=True,check=check,text=True,timeout=6)
    history = home/'probe.jsonl'
    for scenario in ('cli-A','cli-B','sdk-B'):
        events.write_text('')
        env['PROBE_EXPECT'] = scenario[-1]
        command = cli + (['--session',str(history)] if scenario=='cli-A' else ['--no-session'])
        if scenario=='sdk-B':
            mcp = dict(command=sys.executable, args=['-IB',str(fixture.with_name('private_mcp.py'))], exposure='direct')
            (agent/'mcp.json').write_text(json.dumps(dict(mcpServers=dict(proof=mcp))))
            (agent/'settings.json').write_text(json.dumps({'compaction':{'keepRecentTokens':5}}))
            (project/'.pi/extensions').mkdir(parents=True)
            (project/'.pi/extensions/untrusted.ts').write_text("throw new Error('project trust changed')")
            command = ['node','--input-type=module','-e',
                       'const t=await import(process.argv[1]);await t.compareInteractive()',fixture.as_uri()]
        try:
            tmux('new-session','-d','-s','probe','-x','140','-y','42','-c',str(project),
                 'exec '+shlex.join(command))
            wait(lambda:'ready' in events.read_text(), 'native extension '+scenario)
            assert 'sent:' not in events.read_text()
            tmux('send-keys','-t','probe','-l','check-mcp' if scenario=='sdk-B' else 'offline probe')
            tmux('send-keys','-t','probe','Enter')
            wait(lambda: 'sent:' in events.read_text() or 'mismatch:' in events.read_text(), 'local provider')
            if scenario=='cli-A':
                wait(lambda: history.exists() and 'OFFLINE-A' in history.read_text(), 'native saved history')
                saved = history.read_bytes()
                assert 'sent:A' in events.read_text()
            elif scenario=='cli-B':
                assert 'mismatch:A' in events.read_text() and 'sent:' not in events.read_text()
            else:
                wait(lambda: 'OFFLINE-B' in history.read_text(), 'sdk saved history')
                assert history.read_bytes().startswith(saved)
                records = events.read_text().splitlines()
                assert records.count('sent:B')==2 and records.count('prior-A')==2, records
                assert 'native-tools' in records and 'mcp-result' in records, records
                assert (history.read_text().count('OFFLINE-A'),history.read_text().count('OFFLINE-B'))==(1,1)
                assert not (agent/'trust.json').exists()
                tmux('send-keys','-t','probe','-l','/compact')
                tmux('send-keys','-t','probe','Enter')
                wait(lambda: any(json.loads(line)['type']=='compaction' for line in history.read_text().splitlines()),
                     'native SDK compaction')
                more = events.read_text().splitlines()[len(records):]
                assert 'sent:B' in more and 'sent:A' not in more and 'mismatch:A' not in more, more
            assert auth.read_text() == original
            print(scenario,'events',events.read_text().splitlines(),flush=True)
        finally:
            tmux('kill-server',check=False)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as root:
        run(Path(root).resolve())
