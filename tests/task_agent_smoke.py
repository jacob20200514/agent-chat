"""Real Pi SDK, empty HOME and a local provider. No auth file or foreground transcript."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from private_profiles import node_command

root = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as scratch:
    home = Path(scratch).resolve()
    project = home/'project'
    project.mkdir()
    (project/'.pi').mkdir()
    (project/'.pi/settings.json').write_text('{}')
    (project/'.pi/extensions').mkdir()
    (project/'.pi/extensions/check.ts').write_text("throw new Error('NO_AUTO_TRUST')")
    agent = home/'.pi/agent'
    extensions = agent/'extensions'
    extensions.mkdir(parents=True)
    shutil.copy(root/'private_provider.ts',extensions/'provider.ts')
    (agent/'AGENTS.md').write_text('AGENT_RULE_SDK')
    (agent/'mcp.json').write_text(json.dumps(dict(mcpServers=dict(proof=dict(command=sys.executable,
        args=['-I','-B',str(root/'private_mcp.py')],exposure='direct')))))
    env = dict(HOME=str(home),PATH=os.environ['PATH'],PI_OFFLINE='1',TEST_PYTHON=sys.executable,
               TEST_PROVIDER=str(root/'private_fixture.py'))
    (home/'job').write_text(json.dumps([['bash',dict(command='echo SDK-558 > verified.txt')],['mcp__proof__sample',{}]]))
    job = dict(provider='openai-codex',id='gpt-6.2-sol',reasoning='high',context='scope-A',
               skills=[dict(name='scope-skill',path='demo')],order=dict(goal='验收演练'))
    result = subprocess.run(node_command('task_agent.mjs'),cwd=project,env=env,input=json.dumps(job),
                            text=True,capture_output=True,timeout=45)
    assert result.returncode==0,result.stderr[-500:]
    data = json.loads(result.stdout.strip().splitlines()[-1])
    assert data['output']=='FIXTURE-PASSED' and len(data['calls'])==3
    assert not data['projectTrusted'] and not (agent/'settings.json').exists()
    assert (project/'verified.txt').read_text().strip()=='SDK-558'
    trace = [json.loads(r) for r in (home/'trace').read_text().splitlines()]
    assert 'MCP_SAMPLE_91' in str(trace[-1])
    for t in trace:
        assert t['id']==job['id'] and 'scope-A' in str(t) and 'scope-skill' in str(t)
        assert 'AGENT_RULE_SDK' in str(t) and 'NO_AUTO_TRUST' not in str(t)
    assert 'codemode' in data['tools']
    assert not list(agent.rglob('*.jsonl'))
    (home/'reject-quota').touch()
    result = subprocess.run(node_command('task_agent.mjs'),cwd=project,env=env,input=json.dumps(job),
                            text=True,capture_output=True,timeout=45)
    assert result.returncode==0 and json.loads(result.stdout.strip().splitlines()[-1])=={'type':'quota'},result.stderr[-200:]
    print('SDK: explicit quota refusal before any tool')
    (home/'job').write_text(json.dumps([['bash',dict(command='sleep 20 & echo $! > pid; wait; touch late')]]))
    with subprocess.Popen(node_command('task_agent.mjs'),cwd=project,env=env,stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as proc:
        proc.stdin.write(json.dumps(job))
        proc.stdin.close()
        try:
            for _ in range(150):
                if (project/'pid').exists():
                    break
                time.sleep(.1)
            pid = int((project/'pid').read_text())
            os.kill(pid,0)
            proc.terminate()
            proc.wait(timeout=8)
            assert proc.returncode!=0
            for _ in range(35):
                try:
                    os.kill(pid,0)
                except ProcessLookupError:
                    break
                time.sleep(.1)
            else:
                raise AssertionError('background command survived cancellation')
            assert not (project/'late').exists()
        finally:
            if proc.poll() is None:
                proc.kill()
    print('SDK cancellation: active command child gone, no late write')
    print('SDK: Sol High, native tools, extension, MCP, trust, scoped requests, 3 calls, no session files')
