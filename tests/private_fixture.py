"""Synthetic provider boundary for private_smoke.py. Runs only inside the test HOME."""
import json
from pathlib import Path
import sys
import time

base = Path.home()
data = json.load(sys.stdin)
messages = data['context']['messages']
with (base / 'trace').open('a') as output:
    print(json.dumps(data, ensure_ascii=False), file=output)
usage = dict(input=100, output=20, cacheRead=0, cacheWrite=0, totalTokens=120,
             cost=dict(input=0, output=0, cacheRead=0, cacheWrite=0, total=0))
msg = dict(role='assistant', content=[], model=data['id'], provider='openai-codex',
           api='openai-codex-responses', usage=usage, timestamp=int(time.time()*1000), stopReason='stop')


def event(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)


event('start', partial=msg)
if (base/'reject-quota').exists():
    (base/'reject-quota').unlink()
    msg.update(stopReason='error',errorMessage='Codex error: The usage limit has been reached')
    event('error',reason='error',error=msg)
    sys.exit(0)
jobs = base / 'job'
tasks = json.loads(jobs.read_text()) if jobs.exists() else []
if tasks:
    name, args = tasks.pop(0)
    jobs.write_text(json.dumps(tasks))
    call = dict(type='toolCall', id='t' + str(time.time_ns()), name=name, arguments=args)
    msg['content'].append(call)
    msg['stopReason'] = 'toolUse'
    event('toolcall_start', partial=msg, contentIndex=0)
    event('toolcall_delta', partial=msg, contentIndex=0, delta=json.dumps(args))
    event('toolcall_end', partial=msg, contentIndex=0, toolCall=call)
else:
    if messages[-1].get('role') == 'toolResult' and 'run sleep' in str(messages[-4:]):
        time.sleep(2)  # queue the next user prompt while the first final is streaming
    result = 'FIXTURE-PASSED'
    if 'LEARN-NATIVE-635' in str(messages[-1]):
        result += '\n<!--ab:learn-->'
    if 'JOB-DEMO-accept' in str(messages[-1]) and '已委托的独立后台工作' in str(messages[0]):
        result = json.dumps(dict(text='JOB-ACCEPTED-389'))
    if 'JOB-PARALLEL-' in str(messages[-1]) and '已委托的独立后台工作' in str(messages[0]):
        token = 'X' if 'JOB-PARALLEL-X' in str(messages[-1]) else 'Y'
        (base/('working-'+token)).touch()
        for _ in range(250):
            if (base/'unblock-jobs').exists():
                break
            time.sleep(.1)
        result = json.dumps(dict(text='DONE-PARALLEL-'+token))
    if (base/'long-idle').exists():
        (base/'long-idle').unlink()
        usage.update(input=185000,totalTokens=185020)
    if (base / 'fill-context').exists():
        (base / 'fill-context').rename(base / 'hold-compaction')
        time.sleep(.9)
        usage.update(input=255902, totalTokens=255922)
        result = 'CONFIRM-BEFORE-COMPACTION'
    elif (base / 'hold-compaction').exists():
        (base / 'compressing').touch()
        for _ in range(150):
            if not (base / 'hold-compaction').exists():
                break
            time.sleep(.1)
        result = 'synthetic compact summary'
    if messages[-1].get('toolName') in ('history_search','private_search'):
        result += ' #' + json.loads(messages[-1]['content'][0]['text'])['items'][0]['code']
    if (base / 'send').exists():
        result += '\n[[send-file: ' + (base / 'send').read_text() + ' | report]]'
        (base / 'send').unlink()
    msg['content'].append(dict(type='text', text=''))
    event('text_start', partial=msg, contentIndex=0)
    msg['content'][0]['text'] = result
    event('text_delta', partial=msg, contentIndex=0, delta=result)
    event('text_end', partial=msg, contentIndex=0, content=result)
event('done', reason=msg['stopReason'], message=msg)
